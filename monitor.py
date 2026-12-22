"""
Webサイト新商品・再入荷・値下げ監視スクリプト
  - 新商品追加・再入荷(在庫復活)・値下げ(5%以上)検知（seen_items テーブルで状態永続管理）
  - Shopify JSON 自動対応（__SHOPIFY_JSON__ / ETag・If-Modified-Since / 在庫・サイズ・価格・画像）
  - Shopify 並列取得 ＋ Playwright リソースブロックによる高速巡回
  - キーワードフィルタ（必須 / 除外 / 激アツ優先キーワード＋別Webhook＆メンション通知）
  - Discord Embed 通知（サムネイル画像・価格・在庫・相場チェックリンク付き・自動分割・429リトライ）
  - Gemini API による CSSセレクタ自動判定 ＆ 連続失敗時の自動修復（誤爆防止再ベースライン付き）

使い方:
  1回だけ全サイト実行:  python monitor.py --once
  常時稼働:             python monitor.py
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import html
import json
import os
import re
import sqlite3
import sys
import time
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlparse, urlunparse

import requests

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None
    types = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import db

DB_FILE = os.path.join(BASE_DIR, "monitor_sites.db")

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
PRIORITY_WEBHOOK_URL = os.environ.get("DISCORD_PRIORITY_WEBHOOK_URL", "")
PRIORITY_MENTION = os.environ.get("DISCORD_PRIORITY_MENTION", "@here")
DEFAULT_FILTER_KEYWORDS = os.environ.get("FILTER_KEYWORDS", "")
DEFAULT_PRIORITY_KEYWORDS = os.environ.get("PRIORITY_KEYWORDS", "")
DEFAULT_EXCLUDE_KEYWORDS = os.environ.get("EXCLUDE_KEYWORDS", "")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
DEPRECATED_GEMINI_PREFIXES = ("gemini-2.5-", "gemini-2.0-", "gemini-1.5-", "gemini-4-argon")


def _resolve_gemini_model(raw_model: str) -> str:
    m = (raw_model or "").strip()
    if not m or m.lower().startswith(DEPRECATED_GEMINI_PREFIXES):
        return DEFAULT_GEMINI_MODEL
    return m


GEMINI_MODEL = _resolve_gemini_model(os.environ.get("GEMINI_MODEL", ""))

SHOPIFY_MARKER = "__SHOPIFY_JSON__"
ACRNM_MARKER = "__ACRNM_PRODUCT__"
LOOP_TICK_SEC = 10          # 常時稼働時のチェック周期(秒)
FAIL_NOTIFY_THRESHOLD = 3   # 何回連続失敗で自動修復・警告を行うか
DAILY_REPAIR_RETRY_SEC = int(
    os.environ.get("DAILY_REPAIR_RETRY_SEC", str(24 * 60 * 60))
)  # 失敗継続サイトを1日1回自動修復再試行(秒)
MAX_LINES_PER_SECTION = 15  # 1通知の個別Embed上限（超過分はサマリーEmbedへ）
PRICE_DROP_MIN_RATIO = 0.05 # 値下げ通知の最小下落率（5%）
PRICE_DROP_MAX_RATIO = 0.90 # 90%以上の瞬間下落は通貨切替・異常値とみなして除外
SHOPIFY_MAX_WORKERS = 6     # Shopify並列取得数

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

TRACKING_QUERY_EXACT = {
    "fbclid", "gclid", "yclid", "msclkid", "ref", "referer", "referrer",
    "source", "sort", "sort_by", "order", "page", "limit", "per_page",
    "variant", "_pos", "_sid", "_ss", "_fid", "srsltid", "view",
    "lang", "locale", "currency",
}

BLOCKED_DOMAINS = (
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "connect.facebook.net",
    "hotjar.com",
    "clarity.ms",
    "analytics.tiktok.com",
    "googlesyndication.com",
    "googleadservices.com",
)

SOLD_OUT_KEYWORDS = (
    "sold out", "soldout", "sold-out", "out of stock", "out-of-stock",
    "売り切れ", "売切", "在庫なし", "在庫切れ", "品切れ", "販売終了",
)

# 各要素から「テキスト」「生テキスト」「行分割」「ブランド」「画像alt」「リンク先」「画像URL」「クラス名」を取り出すJS
EXTRACT_JS = """
els => els.map(el => {
  const a = el.tagName === 'A'
    ? el
    : (el.querySelector('a[href]') || el.closest('a[href]'));
  const imgEl = el.querySelector('img') || (el.closest('a') ? el.closest('a').querySelector('img') : null);
  let imgSrc = '';
  let imgAlt = '';
  if (imgEl) {
    imgAlt = (imgEl.getAttribute('alt') || '').trim();
    const raw = imgEl.getAttribute('src')
      || imgEl.getAttribute('data-src')
      || imgEl.getAttribute('data-original')
      || imgEl.currentSrc
      || '';
    if (raw && !raw.startsWith('data:')) {
      try {
        imgSrc = new URL(raw, location.href).href;
      } catch (e) {
        imgSrc = '';
      }
    }
  }

  const stripNoise = (root) => {
    root.querySelectorAll('script, style, noscript, template, svg, .sr-only, .visually-hidden, [class*="sr-only"], [aria-hidden="true"]').forEach(n => n.remove());
  };

  let domBrand = (el.getAttribute('data-brand') || el.getAttribute('data-vendor') || '').trim();
  if (!domBrand) {
    const brandSelectors = [
      '[class*="vendor"]',
      '[class*="brand"]',
      '[class*="designer"]',
      '[class*="maker"]',
      '[data-testid*="brand"]',
      '[data-testid*="vendor"]',
      '[data-test-id*="brand"]',
      '[data-brand]',
      '[itemprop="brand"]',
      'a[href*="/collections/"]:not([href*="/products/"])'
    ];
    for (const sel of brandSelectors) {
      const cand = el.querySelector(sel);
      if (cand) {
        const cloneCand = cand.cloneNode(true);
        stripNoise(cloneCand);
        const t = (cloneCand.textContent || '').replace(/\\s+/g, ' ').trim();
        if (t && t.length <= 60) {
          domBrand = t;
          break;
        }
      }
    }
  }

  const rawClone = el.cloneNode(true);
  rawClone.querySelectorAll('script, style, noscript, template').forEach(n => n.remove());
  const rawText = (rawClone.textContent || '').replace(/\\s+/g, ' ').trim();

  const cleanClone = el.cloneNode(true);
  stripNoise(cleanClone);
  cleanClone.querySelectorAll('button').forEach(n => n.remove());

  const blockTags = new Set(['DIV', 'P', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'LI', 'A', 'SPAN', 'SECTION', 'ARTICLE', 'DT', 'DD', 'BR']);
  const chunks = [];
  const walkLines = (node) => {
    if (node.nodeType === Node.TEXT_NODE) {
      chunks.push(node.textContent || '');
    } else if (node.nodeType === Node.ELEMENT_NODE) {
      const isBreak = blockTags.has(node.tagName);
      if (isBreak) chunks.push('\\n');
      for (const ch of Array.from(node.childNodes)) {
        walkLines(ch);
      }
      if (isBreak) chunks.push('\\n');
    }
  };
  walkLines(cleanClone);

  const lines = [];
  let prevLine = '';
  for (const part of chunks.join('').split('\\n')) {
    const cleanLine = part.replace(/\\s+/g, ' ').trim();
    if (cleanLine && cleanLine !== prevLine) {
      lines.push(cleanLine);
      prevLine = cleanLine;
    }
  }

  let text = lines.join(' ').trim();
  if (!text) {
    text = (el.innerText || '').trim() || rawText;
  }

  return {
    text: text,
    rawText: rawText,
    lines: lines,
    domBrand: domBrand,
    imgAlt: imgAlt,
    href: a ? a.href : '',
    img: imgSrc,
    className: typeof el.className === 'string' ? el.className : ''
  };
})
"""

# Geminiに渡す前にHTMLを大幅軽量化するJS（トークン節約＆精度向上）
CLEAN_HTML_JS = """
() => {
  const root = (document.querySelector('main') || document.body).cloneNode(true);
  root.querySelectorAll('script, style, noscript, svg, iframe, template, header, nav, footer').forEach(el => el.remove());

  const keepAttrs = new Set(['id', 'class', 'href', 'is', 'data-test-id', 'data-testid', 'role']);
  const walk = (node) => {
    if (node.nodeType === Node.ELEMENT_NODE) {
      for (const attr of Array.from(node.attributes)) {
        if (!keepAttrs.has(attr.name)) {
          node.removeAttribute(attr.name);
        } else if (attr.value.length > 120) {
          node.setAttribute(attr.name, attr.value.slice(0, 120));
        }
      }
      for (const child of Array.from(node.childNodes)) {
        walk(child);
      }
    } else if (node.nodeType === Node.TEXT_NODE) {
      const t = node.textContent.replace(/\\s+/g, ' ').trim();
      node.textContent = t.length > 80 ? t.slice(0, 80) : t;
    } else if (node.nodeType === Node.COMMENT_NODE) {
      node.remove();
    }
  };
  walk(root);
  return root.innerHTML.replace(/\\s+/g, ' ').slice(0, 28000);
}
"""


# ---------------------------------------------------------------- URL正規化・パース補助
def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()[:300]


def normalize_item_url(raw_url: str) -> str:
    """追跡・ソート・バリアント系クエリやShopifyコレクションパスの揺れを吸収しURLを正規化する"""
    raw_url = (raw_url or "").strip()
    if not raw_url.lower().startswith(("http://", "https://")):
        return raw_url

    try:
        parsed = urlparse(raw_url)
    except Exception:
        return raw_url

    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path or "/"

    # Shopifyの /collections/.../products/<handle> やロケールプレフィックス付きを /products/<handle> に統一
    m = re.match(r"^(?:/[a-z]{2}(?:-[a-z]{2})?)?/collections/[^/]+/products/([^/]+)/?$", path, re.IGNORECASE)
    if m:
        path = f"/products/{m.group(1)}"
    elif path != "/":
        path = path.rstrip("/") or "/"

    filtered_qs = []
    if parsed.query:
        for k, v in parse_qsl(parsed.query, keep_blank_values=False):
            kl = k.lower()
            if kl.startswith(("utm_", "pr_")) or kl in TRACKING_QUERY_EXACT:
                continue
            filtered_qs.append((k, v))
        filtered_qs.sort(key=lambda kv: (kv[0].lower(), kv[1]))

    query = urlencode(filtered_qs, doseq=True)
    return urlunparse((scheme, netloc, path, "", query, ""))


def extract_price(text: str) -> tuple[float | None, str]:
    """テキストから通貨表記付き価格の数値と表示用文字列を抽出する"""
    if not text:
        return None, ""
    patterns = [
        (r"(?:¥|￥|JPY\s*)\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]{1,2}))?", "yen"),
        (r"([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]{1,2}))?\s*円", "yen"),
        (r"(?:£|GBP\s*)\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]{1,2}))?", "gbp"),
        (r"([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]{1,2}))?\s*(?:GBP|£)", "gbp"),
        (r"([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]{1,2}))?\s*(?:EUR|€)", "eur"),
        (r"(?:EUR|€)\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]{1,2}))?", "eur"),
        (r"\$\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]{1,2}))?", "usd"),
    ]
    for pat, kind in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if not m:
            continue
        int_part = m.group(1).replace(",", "")
        dec_part = m.group(2)
        try:
            val = float(f"{int_part}.{dec_part}" if dec_part else int_part)
        except ValueError:
            continue
        if val <= 0:
            continue
        if kind == "yen":
            return val, (f"¥{int(val):,}" if val.is_integer() else f"¥{val:,.2f}")
        if kind == "gbp":
            return val, (f"£{int(val):,}" if val.is_integer() else f"£{val:,.2f}")
        if kind == "eur":
            return val, (f"{int(val):,} EUR" if val.is_integer() else f"{val:,.2f} EUR")
        return val, (f"${val:,.2f}" if (dec_part and not val.is_integer()) else f"${int(val):,}")
    return None, ""


def detect_price_currency(price_text: str) -> str:
    """価格表示文字列から通貨コード（JPY / GBP / EUR / USD / ''）を判定する"""
    if not price_text:
        return ""
    up = price_text.upper()
    if "¥" in price_text or "￥" in price_text or "JPY" in up or "円" in price_text:
        return "JPY"
    if "£" in price_text or "GBP" in up:
        return "GBP"
    if "€" in price_text or "EUR" in up:
        return "EUR"
    if "$" in price_text or "USD" in up:
        return "USD"
    return ""


def is_valid_price_drop(
    old_price: float | None,
    new_price: float | None,
    old_currency: str = "",
    new_currency: str = "",
) -> tuple[bool, str]:
    """
    有効な値下げ通知対象かを判定する -> (is_valid, skip_reason)
    skip_reason: '' | 'currency_mismatch' | 'extreme_drop'
    """
    if old_price is None or new_price is None or old_price <= 0 or new_price <= 0:
        return False, ""
    old_cur = (old_currency or "").strip().upper()
    new_cur = (new_currency or "").strip().upper()
    if old_cur and new_cur and old_cur != new_cur:
        return False, "currency_mismatch"
    drop_ratio = (old_price - new_price) / old_price
    if drop_ratio < PRICE_DROP_MIN_RATIO:
        return False, ""
    if drop_ratio >= PRICE_DROP_MAX_RATIO:
        return False, "extreme_drop"
    return True, ""


def format_price_value(val: float | None, raw_str: str = "") -> str:
    if val is None:
        return ""
    if raw_str and ("GBP" in raw_str.upper() or "£" in raw_str):
        return f"£{int(val):,}" if val.is_integer() else f"£{val:,.2f}"
    if raw_str and ("EUR" in raw_str.upper() or "€" in raw_str):
        return f"{int(val):,} EUR" if val.is_integer() else f"{val:,.2f} EUR"
    if raw_str and "$" in raw_str:
        return f"${val:,.2f}" if not val.is_integer() else f"${int(val):,}"
    if val.is_integer():
        return f"¥{int(val):,}"
    return f"¥{val:,.2f}"


SINGLE_BRAND_DOMAINS = {
    "acrnm.com": "ACRONYM",
    "jp.cdgcdgcdg.com": "COMME des GARÇONS",
    "vatokyo.com": "V.A.",
    "store.vatokyo.com": "V.A.",
    "canary---yellow.com": "Virgil Abloh",
}

BRAND_NOISE_EXACT = {
    "new", "new arrival", "new arrivals", "sale", "sold out", "soldout", "sold-out",
    "coming soon", "esaurito", "men", "women", "mens", "womens", "unisex", "kids",
    "regular price", "sale price", "通常価格", "セール価格", "定価", "新着", "新着情報",
    "pick up", "raffle", "releases", "add to cart", "quick view", "view product",
    "slide left", "slide right", "scegli le opzioni", "prezzo scontato",
    "available sizes", "関税・消費税込み", "絞り込み条件", "全て削除", "全色", "新着順",
    "在庫なし含む", "out of stock", "in stock", "売り切れ", "在庫あり",
}

PRODUCT_TYPE_WORDS_EN = {
    "shirt", "shirts", "t-shirt", "t-shirts", "jacket", "jackets", "sneaker", "sneakers",
    "shoes", "shoe", "trousers", "trouser", "pants", "pant", "tee", "tees", "hoodie", "hoodies",
    "dress", "dresses", "skirt", "skirts", "coat", "coats", "bag", "bags", "cap", "caps",
    "hat", "hats", "beanie", "beanies", "sweater", "sweaters", "cardigan", "cardigans",
    "shorts", "polo", "sandal", "sandals", "boot", "boots", "loafer", "loafers",
    "wallet", "wallets", "belt", "belts", "scarf", "scarves", "gloves", "glove",
    "socks", "sock", "vest", "vests", "parka", "parkas", "blouson", "knit", "knits",
    "denim", "jeans", "backpack", "tote", "pouch", "necklace", "bracelet", "ring",
    "earring", "earrings", "sunglasses", "watch", "keychain", "slipper", "slippers",
    "pullover", "sweatshirt", "sweatpants", "capris", "flats", "flat",
}

PRODUCT_TYPE_WORDS_JA = (
    "シャツ", "ジャケット", "パンツ", "スニーカー", "パーカー", "コート",
    "バッグ", "キャップ", "ブーツ", "ニット", "トラウザー", "シューズ", "Tシャツ",
)

_SIZE_LIST_RE = re.compile(r"^(?:(?:XXS|XS|S|M|L|XL|XXL|XXXL|OS|ONE\s*SIZE|[0-9]+(?:\.[0-9]+)?(?:US|UK|EU|JP|CM)?)\s*)+$", re.I)


def _clean_brand_candidate(raw: str) -> str:
    s = re.sub(r"\s+", " ", raw or "").strip()
    s = re.sub(r"^(?:販売元|ブランド|brand|vendor)\s*[:：]\s*", "", s, flags=re.I).strip()
    if not s or len(s) > 50:
        return ""
    low = s.lower()
    if low in BRAND_NOISE_EXACT:
        return ""
    if re.search(r"[¥￥$€£]|(?:^|\s)(?:JPY|EUR|GBP|USD)(?:\s|$)|円", s, re.I):
        return ""
    if re.fullmatch(r"[\d\s.,/%+-]+", s) or _SIZE_LIST_RE.fullmatch(s):
        return ""
    if any(kw in low for kw in SOLD_OUT_KEYWORDS):
        return ""
    tokens = re.findall(r"[a-z0-9-]+", low)
    if any(tok in PRODUCT_TYPE_WORDS_EN for tok in tokens):
        return ""
    if any(jp_w.lower() in low for jp_w in PRODUCT_TYPE_WORDS_JA):
        return ""
    return s


def extract_brand_from_text(title: str, url: str = "") -> str:
    t = re.sub(r"\s+", " ", title or "").strip()
    if not t:
        return ""

    # 1. "BRAND Men's ..." / "Nike Mens ..." / "Vans x Lil Uzi Mens ..."
    m_gender = re.match(
        r"^(.{2,45}?)\s+(?:Men's|Women's|Mens|Womens|Unisex)\b",
        t,
    )
    if m_gender:
        cand = _clean_brand_candidate(m_gender.group(1))
        if cand:
            return cand

    # 2. Leading ALL-CAPS brand words (e.g. "A.PRESSE Men's...", "ALAÏA Women's...", "YOKE Goat...")
    m_caps = re.match(
        r"^([A-ZÀ-ÖØ-Þ][A-ZÀ-ÖØ-Þ0-9.'’&-]*(?:\s+(?:x|&|by|de|des|du|[A-ZÀ-ÖØ-Þ0-9.'’&-]+)){0,4})\s+(?=[A-ZÀ-ÖØ-Þ]?[a-zà-öø-þぁ-んァ-ヶ一-龥])",
        t,
    )
    if m_caps:
        cand = _clean_brand_candidate(m_caps.group(1))
        if cand and len(cand) >= 2:
            return cand

    return ""


def extract_brand(
    dom_brand: str,
    lines: list[str],
    img_alt: str,
    title: str,
    url: str = "",
) -> str:
    if url:
        try:
            host = urlparse(url).netloc.lower()
            if host in SINGLE_BRAND_DOMAINS:
                return SINGLE_BRAND_DOMAINS[host]
        except Exception:
            pass

    cand = _clean_brand_candidate(dom_brand)
    if cand:
        return cand

    meaningful_lines = []
    for ln in lines or []:
        s = re.sub(r"\s+", " ", ln or "").strip()
        if not s:
            continue
        if s.lower() in BRAND_NOISE_EXACT:
            continue
        if re.search(r"[¥￥$€£]|円", s):
            continue
        if _SIZE_LIST_RE.fullmatch(s):
            continue
        meaningful_lines.append(s)

    if len(meaningful_lines) >= 2:
        first_cand = _clean_brand_candidate(meaningful_lines[0])
        if first_cand and len(first_cand) <= 45 and len(first_cand.split()) <= 6:
            return first_cand

    if img_alt and " - " in img_alt:
        alt_first = _clean_brand_candidate(img_alt.split(" - ", 1)[0])
        if alt_first and alt_first.lower() in (title or "").lower():
            return alt_first

    return extract_brand_from_text(title, url)


def is_sold_out(text: str, class_name: str = "") -> bool:
    haystack = f"{text or ''} {class_name or ''}".lower()
    return any(kw in haystack for kw in SOLD_OUT_KEYWORDS)


def detect_error_or_block_page(
    page_title: str,
    body_text: str,
    http_status: int | None = None,
) -> str:
    """Bot対策・エラーページを検出した場合に理由文字列を返す（通常時は空文字）"""
    if http_status in (403, 429, 503):
        return f"HTTP {http_status}"

    combined = f"{page_title or ''}\n{body_text or ''}".lower()
    if "reference cpr:" in combined:
        return "Akamai Bot対策/エラーページ (Reference CPR)"
    if "reference bot:" in combined:
        return "Akamai Bot対策 (Reference BOT)"
    if "something went wrong" in combined and any(
        kw in combined for kw in ("please try again", "report issue", "reference")
    ):
        return "エラーページ (Something went wrong)"
    if "access denied" in combined and (
        any(kw in combined for kw in ("reference #", "edgesuite.net", "you don't have permission"))
        or len((body_text or "").strip()) < 500
    ):
        return "Access Denied"
    if (
        "attention required! | cloudflare" in combined
        or ("just a moment" in combined and "cloudflare" in combined)
        or "checking your browser before accessing" in combined
    ):
        return "Cloudflare Bot対策"
    if any(
        kw in combined
        for kw in (
            "verify you are human",
            "are you a human",
            "pardon our interruption",
            "request unsuccessful. incapsula",
        )
    ):
        return "Bot対策/認証ページ"
    return ""


def parse_keywords(raw: str) -> list[str]:
    if not raw:
        return []
    parts = re.split(r"[,，、\r\n]+", raw)
    seen = set()
    result = []
    for p in parts:
        kw = p.strip().lower()
        if kw and kw not in seen:
            seen.add(kw)
            result.append(kw)
    return result


def merge_keywords(*raws: str) -> list[str]:
    seen = set()
    merged = []
    for raw in raws:
        for kw in parse_keywords(raw):
            if kw not in seen:
                seen.add(kw)
                merged.append(kw)
    return merged


def evaluate_item_keywords(
    item: dict,
    filter_kws: list[str],
    priority_kws: list[str],
    exclude_kws: list[str],
) -> tuple[bool, list[str]]:
    """除外・必須・優先キーワードを評価し、(通知許可, 一致した優先KWリスト) を返す"""
    haystack = f"{item.get('brand', '')} {item.get('title', '')} {item.get('url', '')}".lower()
    if exclude_kws and any(kw in haystack for kw in exclude_kws):
        return False, []
    if filter_kws and not any(kw in haystack for kw in filter_kws):
        return False, []
    matched_priority = [kw for kw in priority_kws if kw in haystack]
    return True, matched_priority


# ---------------------------------------------------------------- Discord
def _embed_char_count(embed: dict) -> int:
    total = len(embed.get("title", "")) + len(embed.get("description", ""))
    total += len(embed.get("footer", {}).get("text", ""))
    total += len(embed.get("author", {}).get("name", ""))
    for f in embed.get("fields", []):
        total += len(f.get("name", "")) + len(f.get("value", ""))
    return total


def post_discord_webhook(payload: dict, webhook_url: str = "", max_retries: int = 3) -> bool:
    target_url = (webhook_url or WEBHOOK_URL or "").strip()
    if not target_url:
        print("  [警告] DISCORD_WEBHOOK_URL が未設定のため通知できません")
        return False

    for attempt in range(max_retries + 1):
        try:
            res = requests.post(target_url, json=payload, timeout=15)
            if res.status_code < 300:
                return True
            if res.status_code == 429:
                retry_after = 1.5
                try:
                    retry_after = float(res.json().get("retry_after", retry_after))
                except Exception:
                    hdr = res.headers.get("Retry-After")
                    if hdr:
                        try:
                            retry_after = float(hdr)
                        except ValueError:
                            pass
                wait_sec = min(30.0, max(0.5, retry_after) + 0.5)
                print(f"  [情報] Discordレート制限(429): {wait_sec:.1f}秒待機後に再送します")
                time.sleep(wait_sec)
                continue
            if res.status_code >= 500 and attempt < max_retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            print(f"  [警告] Discord送信エラー: {res.status_code} {res.text[:150]}")
            return False
        except Exception as e:
            if attempt < max_retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            print(f"  [警告] Discordへの送信に失敗しました: {e}")
            return False
    return False


def split_text_chunks(message: str, limit: int = 1900) -> list[str]:
    if len(message) <= limit:
        return [message]
    chunks = []
    current = ""
    for line in message.splitlines(keepends=True):
        if len(line) > limit:
            if current:
                chunks.append(current.rstrip("\n"))
                current = ""
            for i in range(0, len(line), limit):
                chunks.append(line[i : i + limit].rstrip("\n"))
        elif len(current) + len(line) > limit:
            chunks.append(current.rstrip("\n"))
            current = line
        else:
            current += line
    if current:
        chunks.append(current.rstrip("\n"))
    return chunks or [message[:limit]]


def send_discord(message: str, webhook_url: str = "") -> None:
    chunks = split_text_chunks(message, limit=1900)
    for idx, chunk in enumerate(chunks):
        post_discord_webhook({"content": chunk}, webhook_url=webhook_url)
        if idx < len(chunks) - 1:
            time.sleep(0.5)


def send_discord_embeds(embeds: list[dict], content: str = "", webhook_url: str = "") -> None:
    if not embeds:
        if content:
            send_discord(content, webhook_url=webhook_url)
        return

    batches: list[list[dict]] = []
    current_batch: list[dict] = []
    current_chars = len(content or "")

    for emb in embeds:
        emb_chars = _embed_char_count(emb)
        if current_batch and (len(current_batch) >= 10 or current_chars + emb_chars > 5500):
            batches.append(current_batch)
            current_batch = [emb]
            current_chars = emb_chars
        else:
            current_batch.append(emb)
            current_chars += emb_chars
    if current_batch:
        batches.append(current_batch)

    for idx, batch in enumerate(batches):
        payload: dict = {"embeds": batch}
        if idx == 0 and content:
            payload["content"] = content[:1900]
        post_discord_webhook(payload, webhook_url=webhook_url)
        if idx < len(batches) - 1:
            time.sleep(0.5)


def _clean_title_for_search(title: str) -> str:
    # 末尾の価格表記や余計な括弧を削って検索精度を上げる
    t = re.sub(r"\s*\([¥￥$]?[0-9,]+(?:\.[0-9]+)?円?\)\s*$", "", title or "")
    t = re.sub(r"[¥￥][0-9,]+(?:\.[0-9]+)?", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:60]


def build_market_links(title: str) -> str:
    query_str = _clean_title_for_search(title)
    if not query_str:
        return ""
    q = quote(query_str, safe="")
    return (
        f"[メルカリ(売切)](https://jp.mercari.com/search?keyword={q}&status=sold_out%7Ctrading) | "
        f"[ヤフオク](https://auctions.yahoo.co.jp/search/search?p={q}) | "
        f"[スニダン](https://snkrdunk.com/search/result?keyword={q}) | "
        f"[Google](https://www.google.com/search?q={q})"
    )


def build_item_embeds(
    event_type: str,
    site_name: str,
    site_url: str,
    events: list[dict],
    is_priority: bool = False,
) -> list[dict]:
    """
    event_type: 'new' | 'restock' | 'price_drop'
    events: [{"item": dict, "detail": str, "matched_priority": list[str]}]
    """
    color_map = {
        "new": 0x10B981,        # 緑
        "restock": 0xF59E0B,    # 橙
        "price_drop": 0x3B82F6, # 青
    }
    prefix_map = {
        "new": "🆕 新商品",
        "restock": "🔥 再入荷",
        "price_drop": "📉 値下げ",
    }
    color = 0xEF4444 if is_priority else color_map.get(event_type, 0x10B981)
    prefix = prefix_map.get(event_type, "🆕 新着")
    if is_priority:
        prefix = f"🚨【優先】{prefix}"

    embeds: list[dict] = []
    individual_events = events[:MAX_LINES_PER_SECTION]
    overflow_events = events[MAX_LINES_PER_SECTION:]

    for ev in individual_events:
        item = ev["item"]
        title = (item.get("title") or "(商品名なし)")[:240]
        item_url = item.get("url") or site_url
        price_text = item.get("price_text") or format_price_value(item.get("price"))
        brand = (item.get("brand") or "").strip()
        if not brand:
            brand = extract_brand("", [], "", title, item_url)

        fields = [
            {"name": "ブランド", "value": (brand or "不明")[:256], "inline": True},
        ]
        if price_text:
            fields.append({"name": "価格", "value": price_text, "inline": True})
        if ev.get("detail"):
            fields.append({"name": "変更内容", "value": ev["detail"][:1024], "inline": False})
        if ev.get("matched_priority"):
            fields.append({
                "name": "一致キーワード",
                "value": ", ".join(ev["matched_priority"])[:1024],
                "inline": False,
            })

        emb: dict = {
            "title": f"{prefix}: {title}"[:256],
            "color": color,
            "fields": fields,
            "footer": {"text": f"{site_name}"},
        }
        if item_url.startswith(("http://", "https://")):
            emb["url"] = item_url
        img = (item.get("image_url") or "").strip()
        if img.startswith(("http://", "https://")):
            emb["thumbnail"] = {"url": img}
        embeds.append(emb)

    if overflow_events:
        lines = []
        for ev in overflow_events:
            it = ev["item"]
            t = (it.get("title") or "(商品名なし)")[:60]
            b = (it.get("brand") or "").strip() or extract_brand("", [], "", it.get("title") or "", it.get("url") or "")
            u = it.get("url") or ""
            p = it.get("price_text") or ""
            b_part = f"[{b}] " if b and not t.lower().startswith(b.lower()) else ""
            p_part = f" ({p})" if p else ""
            if u.startswith(("http://", "https://")):
                lines.append(f"・{b_part}[{t}]({u}){p_part}")
            else:
                lines.append(f"・{b_part}{t}{p_part}")

        # 1 Embed の description 上限4096文字に収まるように分割
        chunk_lines: list[str] = []
        chunk_len = 0
        for line in lines:
            if chunk_lines and chunk_len + len(line) + 1 > 3800:
                emb_cont: dict = {
                    "title": f"{prefix}: {site_name}（追加リスト続き）"[:256],
                    "description": "\n".join(chunk_lines),
                    "color": color,
                }
                if site_url.startswith(("http://", "https://")):
                    emb_cont["url"] = site_url
                embeds.append(emb_cont)
                chunk_lines = [line]
                chunk_len = len(line)
            else:
                chunk_lines.append(line)
                chunk_len += len(line) + 1
        if chunk_lines:
            emb_extra: dict = {
                "title": f"{prefix}: {site_name}（その他 {len(overflow_events)}件）"[:256],
                "description": "\n".join(chunk_lines),
                "color": color,
            }
            if site_url.startswith(("http://", "https://")):
                emb_extra["url"] = site_url
            embeds.append(emb_extra)

    return embeds


# ---------------------------------------------------------------- DB
def connect_db(db_file: str = DB_FILE):
    return db.connect_db(db_file)


def prepare_db(conn) -> bool:
    return db.prepare_db(conn)


def load_snapshot(raw):
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, TypeError):
        return None


def migrate_last_value_to_seen(conn: sqlite3.Connection, site_id: int, last_value: str) -> int:
    """旧形式の last_value（JSON辞書）から seen_items へ初回のみ自動移行"""
    cur = conn.cursor()
    count = cur.execute(
        "SELECT COUNT(*) FROM seen_items WHERE site_id = ?", (site_id,)
    ).fetchone()[0]
    if count > 0:
        return count

    old = load_snapshot(last_value)
    if not old:
        return 0

    now_str = datetime.now().isoformat(timespec="seconds")
    rows = [
        (site_id, normalize_item_url(k), str(v)[:200], now_str, -1, None, "", "", "", now_str)
        for k, v in old.items()
    ]
    cur.executemany(
        """
        INSERT OR IGNORE INTO seen_items
        (site_id, item_key, title, first_seen, in_stock, price, price_currency, available_variants, image_url, last_seen)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    return len(rows)


# ---------------------------------------------------------------- Shopify JSON
def build_shopify_json_candidates(url: str) -> list[str]:
    """URLからShopifyのproducts.json候補URLを生成（単一商品ページは除外）"""
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return []
    path = parsed.path.rstrip("/")
    if "/products/" in path:
        return []

    origin = f"{parsed.scheme}://{parsed.netloc}"
    candidates = []

    m = re.search(r"(/collections/[^/]+)", path)
    if m:
        prefix_idx = path.find(m.group(1))
        localized_base = path[: prefix_idx + len(m.group(1))]
        candidates.append(f"{origin}{localized_base}/products.json?limit=250")
        if localized_base != m.group(1):
            candidates.append(f"{origin}{m.group(1)}/products.json?limit=250")
    elif path in ("", "/"):
        candidates.append(f"{origin}/products.json?limit=250")

    return candidates


def fetch_shopify_products(
    url: str,
    timeout_sec: int = 15,
    etag: str = "",
    last_modified: str = "",
) -> dict:
    """
    Shopify JSON APIから商品一覧を取得する。
    返り値:
      {"status": "ok"|"not_modified"|"error", "items": dict, "etag": str, "last_modified": str, "error": str}
    """
    candidates = build_shopify_json_candidates(url)
    if not candidates:
        return {"status": "error", "items": {}, "etag": etag, "last_modified": last_modified, "error": "非対応URL"}

    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    last_err = "Shopify JSON から取得できませんでした"
    for api_url in candidates:
        try:
            res = requests.get(api_url, headers=headers, timeout=timeout_sec)
            if res.status_code == 304:
                return {
                    "status": "not_modified",
                    "items": {},
                    "etag": res.headers.get("ETag") or etag,
                    "last_modified": res.headers.get("Last-Modified") or last_modified,
                    "error": "",
                }
            if res.status_code != 200:
                last_err = f"HTTP {res.status_code}"
                continue

            data = res.json()
            products = data.get("products")
            if not isinstance(products, list) or not products:
                continue

            items: dict[str, dict] = {}
            for prod in products:
                handle = prod.get("handle")
                raw_title = (prod.get("title") or "").strip()
                if not handle or not raw_title:
                    continue
                vendor = (prod.get("vendor") or "").strip()
                if vendor and vendor.lower() not in raw_title.lower():
                    full_title = f"{vendor} {raw_title}"
                else:
                    full_title = raw_title

                variants = prod.get("variants") or []
                avail_flags = [v.get("available") for v in variants if isinstance(v.get("available"), bool)]
                if avail_flags:
                    in_stock = 1 if any(avail_flags) else 0
                    variants_tracked = True
                else:
                    in_stock = -1
                    variants_tracked = False

                available_variants: list[str] = []
                avail_prices: list[float] = []
                all_prices: list[float] = []
                for v in variants:
                    v_title = (v.get("title") or "").strip()
                    v_avail = v.get("available")
                    if v_avail is True and v_title and v_title.lower() != "default title":
                        available_variants.append(v_title)
                    raw_p = v.get("price")
                    if raw_p is not None and str(raw_p).strip() != "":
                        try:
                            p_val = float(str(raw_p).replace(",", ""))
                            if p_val > 0:
                                all_prices.append(p_val)
                                if v_avail is True:
                                    avail_prices.append(p_val)
                        except ValueError:
                            pass

                chosen_price = min(avail_prices) if avail_prices else (min(all_prices) if all_prices else None)
                price_text = format_price_value(chosen_price)

                images = prod.get("images") or []
                image_url = ""
                if images and isinstance(images[0], dict):
                    src = (images[0].get("src") or "").strip()
                    if src.startswith("//"):
                        src = f"https:{src}"
                    if src.startswith(("http://", "https://")):
                        image_url = src

                item_url = normalize_item_url(f"{origin}/products/{handle}")
                items[item_url] = {
                    "title": normalize(full_title)[:250],
                    "brand": normalize(vendor)[:100],
                    "url": item_url,
                    "price": chosen_price,
                    "price_text": price_text,
                    "in_stock": in_stock,
                    "available_variants": available_variants,
                    "variants_tracked": variants_tracked,
                    "image_url": image_url,
                }

            if items:
                return {
                    "status": "ok",
                    "items": items,
                    "etag": res.headers.get("ETag") or "",
                    "last_modified": res.headers.get("Last-Modified") or "",
                    "error": "",
                }
        except Exception as e:
            last_err = str(e)
            continue

    return {"status": "error", "items": {}, "etag": etag, "last_modified": last_modified, "error": last_err}


# ---------------------------------------------------------------- ACRONYM 単体商品ページ直接取得
def _strip_html(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    return normalize(html.unescape(text))


def fetch_acrnm_product(url: str, timeout_sec: int = 15) -> dict:
    """
    acrnm.com の単体商品ページから直接HTMLを取得し、在庫・サイズ・価格・画像を抽出する。
    商品が非公開化されてトップページへリダイレクトされる場合は unlisted 売切状態として正常扱いする。
    """
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    current_url = url
    res = None
    try:
        for _ in range(5):
            res = requests.get(current_url, headers=headers, timeout=timeout_sec, allow_redirects=False)
            if res.status_code in (301, 302, 303, 307, 308):
                location = (res.headers.get("Location") or "").strip()
                if not location:
                    break
                next_url = urljoin(current_url, location)
                parsed_next = urlparse(next_url)
                if (
                    parsed_next.netloc.lower().endswith("acrnm.com")
                    and parsed_next.path.strip("/") == ""
                ):
                    item_url = normalize_item_url(url)
                    slug = urlparse(url).path.strip("/").split("/")[-1] or "PRODUCT"
                    item_dict = {
                        "title": f"ACRONYM {slug} (現在非公開・再公開待ち)"[:250],
                        "brand": "ACRONYM",
                        "url": item_url,
                        "price": None,
                        "price_text": "",
                        "in_stock": 0,
                        "available_variants": [],
                        "variants_tracked": True,
                        "image_url": "",
                        "unlisted": True,
                    }
                    return {
                        "status": "ok",
                        "items": {item_url: item_dict},
                        "etag": "",
                        "last_modified": "",
                        "error": "",
                    }
                current_url = next_url
                continue
            break
    except Exception as e:
        return {"status": "error", "items": {}, "etag": "", "last_modified": "", "error": str(e)}

    if res is None:
        return {"status": "error", "items": {}, "etag": "", "last_modified": "", "error": "レスポンスを取得できませんでした"}
    if res.status_code != 200:
        return {"status": "error", "items": {}, "etag": "", "last_modified": "", "error": f"HTTP {res.status_code}"}

    body = res.text or ""
    m_title = re.search(r'<h1[^>]*class="[^"]*product-overview__title[^"]*"[^>]*>(.*?)</h1>', body, re.S | re.I)
    if not m_title:
        return {"status": "error", "items": {}, "etag": "", "last_modified": "", "error": "ACRONYM商品タイトルが見つかりませんでした"}

    title_main = _strip_html(m_title.group(1))
    m_short = re.search(r'<div[^>]*class="[^"]*product-overview__shortdescription[^"]*"[^>]*>(.*?)</div>', body, re.S | re.I)
    short_desc = _strip_html(m_short.group(1)) if m_short else ""
    full_title = f"{title_main} {short_desc}".strip() if short_desc else title_main
    if "acronym" not in full_title.lower():
        full_title = f"ACRONYM {full_title}"

    m_img = re.search(
        r'<meta[^>]*property=["\']og:image["\'][^>]*content=["\']([^"\']+)["\']',
        body,
        re.I,
    ) or re.search(
        r'<meta[^>]*content=["\']([^"\']+)["\'][^>]*property=["\']og:image["\']',
        body,
        re.I,
    )
    image_url = html.unescape(m_img.group(1)).strip() if m_img else ""
    if image_url.startswith("//"):
        image_url = f"https:{image_url}"
    if not image_url.startswith(("http://", "https://")):
        image_url = ""

    m_price = re.search(r'<div[^>]*class="[^"]*product-overview__price[^"]*"[^>]*>(.*?)</div>', body, re.S | re.I)
    price_block = _strip_html(m_price.group(1)) if m_price else ""
    price_val, price_text = extract_price(price_block)
    sold_flag = is_sold_out(price_block)

    has_cart_form = bool(
        re.search(r'<form[^>]*action=["\'][^"\']*/cart_items["\']', body, re.I)
        or re.search(r'<form[^>]*class="[^"]*new_product_item[^"]*"', body, re.I)
    )
    available_variants: list[str] = []
    m_select = re.search(r'<select[^>]*name=["\']variety_id["\'][^>]*>(.*?)</select>', body, re.S | re.I)
    if m_select:
        for opt_raw in re.findall(r"<option[^>]*>(.*?)</option>", m_select.group(1), re.S | re.I):
            opt_text = _strip_html(opt_raw)
            if opt_text and not is_sold_out(opt_text):
                available_variants.append(opt_text)

    if (has_cart_form or available_variants) and not sold_flag:
        in_stock = 1
    else:
        in_stock = 0
        available_variants = []

    item_url = normalize_item_url(url)
    item_dict = {
        "title": full_title[:250],
        "brand": "ACRONYM",
        "url": item_url,
        "price": price_val,
        "price_text": price_text,
        "in_stock": in_stock,
        "available_variants": available_variants,
        "variants_tracked": True,
        "image_url": image_url,
    }
    return {
        "status": "ok",
        "items": {item_url: item_dict},
        "etag": "",
        "last_modified": "",
        "error": "",
    }


# ---------------------------------------------------------------- Playwright取得
def _route_handler(route) -> None:
    try:
        req = route.request
        if req.resource_type in ("image", "media", "font"):
            route.abort()
            return
        req_url = req.url.lower()
        if any(dom in req_url for dom in BLOCKED_DOMAINS):
            route.abort()
            return
        route.continue_()
    except Exception:
        pass


def launch_browser(p):
    use_linux_headless = (
        sys.platform.startswith("linux")
        or os.environ.get("PLAYWRIGHT_HEADLESS") == "1"
    )
    if use_linux_headless:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-http2",
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars",
            ],
        )
    else:
        browser = p.chromium.launch(
            headless=False,
            args=[
                "--headless=new",
                "--disable-http2",
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars",
            ],
        )
    context = browser.new_context(
        user_agent=USER_AGENT,
        viewport={"width": 1280, "height": 720},
        locale="ja-JP",
    )
    context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    )
    context.route("**/*", _route_handler)
    return browser, context


def extract_items_from_page(page, selector: str) -> dict[str, dict]:
    items: dict[str, dict] = {}
    for row in page.locator(selector).evaluate_all(EXTRACT_JS):
        text = normalize(row.get("text") or "")
        raw_text = normalize(row.get("rawText") or text)
        lines = row.get("lines") or []
        dom_brand = (row.get("domBrand") or "").strip()
        img_alt = (row.get("imgAlt") or "").strip()
        raw_href = (row.get("href") or "").strip()
        img = (row.get("img") or "").strip()
        cls = row.get("className") or ""
        if not text and not raw_href:
            continue

        norm_href = normalize_item_url(raw_href) if raw_href else ""
        if not norm_href and detect_error_or_block_page("", text):
            continue
        key = norm_href or text
        price_val, price_text = extract_price(text)
        sold = is_sold_out(raw_text, cls)
        in_stock = 0 if sold else 1
        brand = extract_brand(dom_brand, lines, img_alt, text, norm_href or getattr(page, "url", ""))

        existing = items.get(key)
        if existing:
            # 同一URL要素が複数マッチした場合は情報量が多い方を残す
            if len(text) > len(existing["title"]):
                existing["title"] = text[:250]
            if brand and not existing.get("brand"):
                existing["brand"] = brand
            if price_val is not None and existing["price"] is None:
                existing["price"] = price_val
                existing["price_text"] = price_text
            if img and not existing["image_url"]:
                existing["image_url"] = img
            if in_stock == 0:
                existing["in_stock"] = 0
        else:
            items[key] = {
                "title": text[:250],
                "brand": brand,
                "url": norm_href if norm_href.startswith(("http://", "https://")) else "",
                "price": price_val,
                "price_text": price_text,
                "in_stock": in_stock,
                "available_variants": [],
                "variants_tracked": False,
                "image_url": img if img.startswith(("http://", "https://")) else "",
            }
    return items


def fetch_items_playwright(page, url: str, selector: str, timeout_ms: int = 10000) -> dict[str, dict]:
    selector = selector.strip() if selector else "body"
    response = page.goto(url, wait_until="domcontentloaded", timeout=max(30000, timeout_ms))
    http_status = response.status if response is not None else None

    def _check_page_block() -> None:
        try:
            title = page.title() or ""
        except Exception:
            title = ""
        try:
            body_text = page.evaluate(
                "() => (document.body && document.body.innerText) ? document.body.innerText.slice(0, 4000) : ''"
            ) or ""
        except Exception:
            body_text = ""
        reason = detect_error_or_block_page(title, body_text, http_status)
        if reason:
            raise ValueError(f"Bot対策・エラーページを検出しました: {reason}")

    _check_page_block()
    try:
        page.wait_for_selector(selector, timeout=timeout_ms)
    except Exception:
        try:
            page.wait_for_selector(selector, state="attached", timeout=5000)
        except Exception:
            _check_page_block()
            raise

    _check_page_block()
    items = extract_items_from_page(page, selector)
    if not items:
        raise ValueError("セレクタに一致する内容が空でした")
    return items


# ---------------------------------------------------------------- Gemini セレクタ自動判定
def ask_gemini_for_selector(url: str, html_snippet: str, feedback: str = "") -> tuple[str, str]:
    if genai is None:
        raise RuntimeError("google-genai が未インストールです。`pip install google-genai` を実行してください。")
    if not GEMINI_API_KEY:
        raise RuntimeError("環境変数 GEMINI_API_KEY が設定されていません。")

    client = genai.Client(api_key=GEMINI_API_KEY)
    prompt = f"""
あなたはWebスクレイピング（Playwright）の専門家です。
以下のECサイトの商品一覧ページHTMLから、「各商品カード（1商品ごとのコンテナ要素、または商品ページへのリンク要素）」を一覧で取得するための最適なCSSセレクタを1つだけ選んでください。

対象URL: {url}

制約:
- 総件数表示（例: #ProductCount, .count）やソートUI、ヘッダー、フッターは絶対に選ばないこと。
- 各要素の内部（または自身）に商品ページへの <a href="..."> と商品名テキストが含まれること。
- ページ内に複数の商品カードがある構造を選び、ハッシュ値やランダム文字列っぽい壊れやすいクラス名は極力避けること。
- Playwrightの page.locator(selector) でそのまま使える標準的なCSSセレクタのみ返すこと。
{f'前回の試行フィードバック: {feedback}' if feedback else ''}

出力は次のJSON形式のみにしてください:
{{"selector": "CSSセレクタ", "reason": "選定理由（日本語・30字以内）"}}

HTML抜粋:
{html_snippet}
"""
    res = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    data = json.loads(res.text)
    return data["selector"].strip(), data.get("reason", "")


def _item_sample_label(item: dict) -> str:
    title = (item.get("title") or "(商品名なし)")[:48]
    tags = []
    if item.get("in_stock") == 1:
        tags.append("在庫あり")
    elif item.get("in_stock") == 0:
        tags.append("売切")
    if item.get("price_text"):
        tags.append(item["price_text"])
    tag_str = f"[{' / '.join(tags)}] " if tags else ""
    return f"{tag_str}{title}"


def detect_selector_with_gemini(url: str, timeout_ms: int = 15000, context=None) -> dict:
    """
    1. Shopify JSON が使えるなら即 __SHOPIFY_JSON__ を返す
    2. acrnm.com の単体商品ページなら __ACRNM_PRODUCT__ を返す
    3. 非対応なら Playwright で HTML を取得 → Gemini でセレクタ推定 → 実機検証
       ※ context が渡された場合は既存ブラウザを使い回し、二重起動を避ける
    """
    shopify_res = fetch_shopify_products(url, timeout_sec=max(10, timeout_ms // 1000))
    if shopify_res.get("status") == "ok" and shopify_res.get("items"):
        shopify_items = shopify_res["items"]
        samples = [_item_sample_label(v) for v in list(shopify_items.values())[:3]]
        return {
            "ok": True,
            "selector": SHOPIFY_MARKER,
            "method": "shopify_json",
            "count": len(shopify_items),
            "samples": samples,
            "items": shopify_items,
            "reason": "Shopify JSON API対応（CSSセレクタ不要・高速取得）",
        }

    parsed = urlparse(url)
    path_clean = parsed.path.strip("/")
    if (
        parsed.netloc.lower().endswith("acrnm.com")
        and path_clean
        and "/" not in path_clean
        and not parsed.query
    ):
        acrnm_res = fetch_acrnm_product(url, timeout_sec=max(10, timeout_ms // 1000))
        if acrnm_res.get("status") == "ok" and acrnm_res.get("items"):
            acrnm_items = acrnm_res["items"]
            is_unlisted = any(v.get("unlisted") for v in acrnm_items.values())
            samples = [_item_sample_label(v) for v in list(acrnm_items.values())[:3]]
            return {
                "ok": True,
                "selector": ACRNM_MARKER,
                "method": "acrnm_product",
                "count": len(acrnm_items),
                "samples": samples,
                "items": acrnm_items,
                "reason": (
                    "ACRONYM商品ページ直接取得（現在非公開・再公開待ち）"
                    if is_unlisted
                    else "ACRONYM商品ページ直接取得（高速・サイズ別在庫対応）"
                ),
            }

    def _run_with_context(ctx) -> dict:
        page = ctx.new_page()
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=max(30000, timeout_ms))
            page.wait_for_timeout(3000)
            http_status = response.status if response is not None else None
            try:
                page_title = page.title() or ""
            except Exception:
                page_title = ""
            try:
                body_text = page.evaluate(
                    "() => (document.body && document.body.innerText) ? document.body.innerText.slice(0, 4000) : ''"
                ) or ""
            except Exception:
                body_text = ""
            block_reason = detect_error_or_block_page(page_title, body_text, http_status)
            if block_reason:
                return {
                    "ok": False,
                    "error": f"Bot対策・エラーページを検出しました: {block_reason}",
                }
            html_snippet = page.evaluate(CLEAN_HTML_JS)

            feedback = ""
            last_selector = ""
            last_reason = ""
            for _ in range(2):
                selector, reason = ask_gemini_for_selector(url, html_snippet, feedback)
                last_selector, last_reason = selector, reason
                try:
                    items = extract_items_from_page(page, selector)
                    url_items = {k: v for k, v in items.items() if k.startswith(("http://", "https://"))}
                    if len(url_items) >= 2:
                        samples = [_item_sample_label(v) for v in list(url_items.values())[:3]]
                        return {
                            "ok": True,
                            "selector": selector,
                            "method": "gemini_css",
                            "count": len(url_items),
                            "samples": samples,
                            "items": items,
                            "reason": reason,
                        }
                    feedback = (
                        f"前回提案の `{selector}` ではリンク付き要素が {len(url_items)} 件しか取れませんでした。"
                        "別の商品カード要素を選んでください。"
                    )
                except Exception as e:
                    feedback = f"前回提案の `{selector}` はエラーになりました（{e}）。有効なCSSセレクタを選んでください。"

            return {
                "ok": False,
                "selector": last_selector,
                "reason": last_reason,
                "error": f"候補 `{last_selector}` で商品を複数件検出できませんでした（単一商品ページやBot対策の可能性があります）。",
            }
        finally:
            page.close()

    if context is not None:
        return _run_with_context(context)

    if sync_playwright is None:
        return {
            "ok": False,
            "needs_playwright": True,
            "error": "このサイトの判定にはPlaywright環境が必要です",
        }

    with sync_playwright() as p:
        browser, own_context = launch_browser(p)
        try:
            return _run_with_context(own_context)
        finally:
            browser.close()


def test_fetch_site(url: str, selector: str, timeout_ms: int = 10000) -> dict:
    """管理画面のテストボタン用：現在のセレクタで何件取れるか確認"""
    sel_clean = selector.strip()
    if sel_clean == SHOPIFY_MARKER:
        res = fetch_shopify_products(url, timeout_sec=max(10, timeout_ms // 1000))
        items = res.get("items") or {}
        if res.get("status") != "ok" or not items:
            return {"ok": False, "error": res.get("error") or "Shopify JSON から商品を取得できませんでした。"}
        return {
            "ok": True,
            "count": len(items),
            "samples": [_item_sample_label(v) for v in list(items.values())[:3]],
        }

    if sel_clean == ACRNM_MARKER:
        res = fetch_acrnm_product(url, timeout_sec=max(10, timeout_ms // 1000))
        items = res.get("items") or {}
        if res.get("status") != "ok" or not items:
            return {"ok": False, "error": res.get("error") or "ACRONYM商品ページから取得できませんでした。"}
        return {
            "ok": True,
            "count": len(items),
            "samples": [_item_sample_label(v) for v in list(items.values())[:3]],
        }

    if sync_playwright is None:
        return {
            "ok": False,
            "needs_playwright": True,
            "error": "このサイトのテストにはPlaywright環境が必要です",
        }

    with sync_playwright() as p:
        browser, context = launch_browser(p)
        page = context.new_page()
        try:
            items = fetch_items_playwright(page, url, selector, timeout_ms)
            return {
                "ok": True,
                "count": len(items),
                "samples": [_item_sample_label(v) for v in list(items.values())[:3]],
            }
        except Exception as e:
            return {"ok": False, "error": str(e)}
        finally:
            page.close()
            browser.close()


# ---------------------------------------------------------------- 通知整形（any_change互換・再ベースライン）
def items_to_snapshot(items: dict[str, dict]) -> dict[str, str]:
    snap = {}
    for k, v in items.items():
        parts = [v.get("title") or ""]
        if v.get("price_text"):
            parts.append(f"({v['price_text']})")
        if v.get("in_stock") == 0:
            parts.append("[売切]")
        snap[k] = " ".join(p for p in parts if p).strip()[:250]
    return snap


def label(key: str, text: str) -> str:
    if key.startswith(("http://", "https://")):
        return f"{text[:80] or '(商品名なし)'}\n  <{key}>"
    return text[:120]


def build_any_change_message(name: str, url: str, old: dict, new: dict) -> str:
    added = [k for k in new if k not in old]
    changed = [k for k in new if k in old and new[k] != old[k]]
    removed = [k for k in old if k not in new]
    parts = [f"🔔 **変更検知: {name}**"]
    if added:
        parts.append("追加:\n" + "\n".join(f"・{label(k, new[k])}" for k in added[:10]))
    if changed:
        parts.append("変更:\n" + "\n".join(f"・{old[k][:40]} ➡️ {label(k, new[k])}" for k in changed[:10]))
    if removed:
        parts.append("削除:\n" + "\n".join(f"・{label(k, old[k])}" for k in removed[:10]))
    parts.append(f"URL: <{url}>")
    return "\n".join(parts)


def _rebaseline_seen_after_repair(
    conn: sqlite3.Connection,
    site_id: int,
    new_items: dict[str, dict],
) -> None:
    """自動修復で取得方式が変わった際の大量誤通知を防ぐため seen_items を再ベースラインする"""
    cur = conn.cursor()
    existing_keys = {
        row[0] for row in cur.execute("SELECT item_key FROM seen_items WHERE site_id = ?", (site_id,))
    }
    existing_norm = {normalize_item_url(k) for k in existing_keys}
    new_keys = set(new_items.keys())

    if existing_norm and new_keys:
        overlap_ratio = len(existing_norm & new_keys) / max(1, len(new_keys))
        if overlap_ratio < 0.5:
            cur.execute("DELETE FROM seen_items WHERE site_id = ?", (site_id,))

    now_str = datetime.now().isoformat(timespec="seconds")
    rows = []
    for k, it in new_items.items():
        avail_json = json.dumps(it.get("available_variants") or [], ensure_ascii=False) if it.get("variants_tracked") else ""
        rows.append((
            site_id,
            k,
            (it.get("title") or "")[:200],
            now_str,
            it.get("in_stock", -1),
            it.get("price"),
            detect_price_currency(it.get("price_text") or ""),
            avail_json,
            it.get("image_url") or "",
            now_str,
        ))
    cur.executemany(
        """
        INSERT OR IGNORE INTO seen_items
        (site_id, item_key, title, first_seen, in_stock, price, price_currency, available_variants, image_url, last_seen)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


# ---------------------------------------------------------------- メイン巡回
def _fetch_fast_http_task(site_row: tuple, has_seen: bool) -> tuple[int, dict]:
    site_id = site_row[0]
    url = site_row[2]
    selector = (site_row[3] or "").strip()
    timeout_ms = site_row[5]
    timeout_sec = max(10, timeout_ms // 1000)

    if selector == ACRNM_MARKER:
        return site_id, fetch_acrnm_product(url, timeout_sec=timeout_sec)

    etag = site_row[17] if has_seen else ""
    last_modified = site_row[18] if has_seen else ""
    res = fetch_shopify_products(
        url,
        timeout_sec=timeout_sec,
        etag=etag or "",
        last_modified=last_modified or "",
    )
    return site_id, res


BOT_BLOCK_KEYWORDS = (
    "bot対策",
    "akamai",
    "http 403",
    "cloudflare",
    "captcha",
    "access denied",
    "reference bot",
)


def is_bot_block_error(err: str) -> bool:
    low = (err or "").lower()
    return any(tok in low for tok in BOT_BLOCK_KEYWORDS)


def effective_check_interval(base_interval: int, fail_count: int, last_error: str = "") -> int:
    base = max(1, int(base_interval or 600))
    fc = int(fail_count or 0)
    if fc < 5:
        return base
    if is_bot_block_error(last_error):
        return max(base, 86400)  # Botブロック時は24時間おきに自動再確認
    return min(21600, max(base, 600 * (2 ** min(fc - 5, 5))))  # その他は最大6時間おき


def _should_attempt_auto_repair(
    next_fail_count: int,
    last_repair_attempt: float,
    mode: str,
    now_ts: float | None = None,
    fetch_err: str = "",
) -> tuple[bool, bool]:
    """
    自動修復を試行すべきかと、日次再試行かどうかを返す -> (should_repair, is_daily_retry)
    - Botブロックエラー時は Gemini API を無駄呼びしないため False を返す
    - 初回: next_fail_count == FAIL_NOTIFY_THRESHOLD
    - 日次再試行: next_fail_count > FAIL_NOTIFY_THRESHOLD かつ前回試行から DAILY_REPAIR_RETRY_SEC 以上経過
    """
    if fetch_err and is_bot_block_error(fetch_err):
        return False, False
    if mode != "new_only" or not GEMINI_API_KEY or genai is None:
        return False, False
    if next_fail_count == FAIL_NOTIFY_THRESHOLD:
        return True, False
    if next_fail_count > FAIL_NOTIFY_THRESHOLD:
        now_val = time.time() if now_ts is None else now_ts
        if (now_val - float(last_repair_attempt or 0)) >= DAILY_REPAIR_RETRY_SEC:
            return True, True
    return False, False


def _process_site_result(
    conn: sqlite3.Connection,
    cur: sqlite3.Cursor,
    r: tuple,
    res: dict,
    rep: dict | None,
    now_str: str,
    repair_attempted: bool = False,
    is_daily_retry: bool = False,
) -> None:
    (
        site_id, name, url, selector, last_value,
        timeout_ms, interval_sec, last_checked, fail_count, mode,
        raw_filter_kw, raw_priority_kw, raw_exclude_kw,
        notify_restock, notify_sold_out_new,
        site_webhook, site_priority_webhook,
        old_etag, old_last_mod, last_repair_attempt,
    ) = r[:20]
    selector = (selector or "").strip()
    status = res.get("status")

    normal_wh = (site_webhook or "").strip() or WEBHOOK_URL
    priority_wh = (site_priority_webhook or "").strip() or PRIORITY_WEBHOOK_URL or normal_wh

    if selector == SHOPIFY_MARKER:
        print(f"[{name}] 結果: {status} (Shopify JSON)")
    elif selector == ACRNM_MARKER:
        if status == "ok" and any(v.get("unlisted") for v in (res.get("items") or {}).values()):
            print(f"[{name}] 結果: ok (ACRONYM高速・現在非公開/再公開待ち)")
        else:
            print(f"[{name}] 結果: {status} (ACRONYM高速)")

    # 2-a) 304 Not Modified
    if status == "not_modified":
        cur.execute(
            "UPDATE sites SET fail_count = 0, last_repair_attempt = 0, last_error = '', last_checked = ?, etag = ?, last_modified = ? WHERE id = ?",
            (time.time(), res.get("etag") or old_etag, res.get("last_modified") or old_last_mod, site_id),
        )
        conn.commit()
        print(f"[{name}] 変更なし (304 Not Modified)")
        return

    # 2-b) 取得失敗
    new_items = res.get("items") or {}
    if status != "ok" or not new_items:
        fetch_err = res.get("error") or "商品を取得できませんでした"
        short_err = fetch_err[:300]
        fail_count += 1
        now_ts = time.time()
        if repair_attempted:
            cur.execute(
                "UPDATE sites SET fail_count = ?, last_checked = ?, last_repair_attempt = ?, last_error = ? WHERE id = ?",
                (fail_count, now_ts, now_ts, short_err, site_id),
            )
        else:
            cur.execute(
                "UPDATE sites SET fail_count = ?, last_checked = ?, last_error = ? WHERE id = ?",
                (fail_count, now_ts, short_err, site_id),
            )
        conn.commit()
        print(f"  -> [{name}] 取得失敗 ({fail_count}回連続): {fetch_err}")

        if fail_count == FAIL_NOTIFY_THRESHOLD or repair_attempted:
            if rep and rep.get("ok"):
                new_sel = rep["selector"]
                repaired_items = rep.get("items") or {}
                if repaired_items:
                    _rebaseline_seen_after_repair(conn, site_id, repaired_items)
                snap_json = json.dumps(items_to_snapshot(repaired_items), ensure_ascii=False) if repaired_items else last_value
                cur.execute(
                    """
                    UPDATE sites
                    SET selector = ?, fail_count = 0, last_repair_attempt = 0, last_error = '', last_value = ?, etag = '', last_modified = ''
                    WHERE id = ?
                    """,
                    (new_sel, snap_json, site_id),
                )
                conn.commit()
                if is_daily_retry:
                    print(f"  -> [{name}] 定期自動修復成功（{fail_count}回連続失敗から復旧）: {new_sel} ({rep.get('count', 0)}件)")
                    send_discord(
                        f"🔧 **定期自動修復成功: {name}**\n"
                        f"{fail_count}回連続失敗から復旧しました。\n"
                        f"旧: `{selector}` ➡️ 新: `{new_sel}`（{rep.get('count', 0)}件検出・既出再同期済み）\n"
                        f"理由: {rep.get('reason', '')}\nURL: <{url}>",
                        webhook_url=normal_wh,
                    )
                else:
                    print(f"  -> [{name}] 自動修復成功: {new_sel} ({rep.get('count', 0)}件)")
                    send_discord(
                        f"🔧 **セレクタ自動修復: {name}**\n"
                        f"旧: `{selector}` ➡️ 新: `{new_sel}`（{rep.get('count', 0)}件検出・既出再同期済み）\n"
                        f"理由: {rep.get('reason', '')}\nURL: <{url}>",
                        webhook_url=normal_wh,
                    )
            else:
                repair_err = (rep or {}).get("error", "")
                if is_daily_retry:
                    print(f"  -> [{name}] 定期自動修復失敗（次回は24時間後に再試行）: {repair_err or fetch_err}")
                    err_lines = [f"取得原因: {fetch_err}"]
                    if repair_err and repair_err != fetch_err:
                        err_lines.append(f"修復エラー: {repair_err}")
                    send_discord(
                        f"⚠️ **定期自動修復失敗: {name}**\n"
                        f"{fail_count}回連続失敗中のため日次自動修復を再試行しましたが修復できませんでした（次回は24時間後に再試行）。\n"
                        + "\n".join(err_lines)
                        + f"\nURL: <{url}>",
                        webhook_url=normal_wh,
                    )
                else:
                    send_discord(
                        f"⚠️ **取得失敗: {name}**\n"
                        f"{fail_count}回連続で失敗しています。管理画面から「AIで自動判定」をお試しください。\n"
                        f"原因: {fetch_err}\nURL: <{url}>",
                        webhook_url=normal_wh,
                    )
        return

    # 2-c) 差分判定
    if mode == "any_change":
        snap = items_to_snapshot(new_items)
        old = load_snapshot(last_value)
        if old is None:
            print(f"  -> [{name}] 初回登録（全変更監視・{len(snap)}件）")
        else:
            old_norm = {normalize_item_url(k): v for k, v in old.items()}
            if old_norm != snap:
                send_discord(build_any_change_message(name, url, old_norm, snap), webhook_url=normal_wh)
                print(f"  -> [{name}] 変更検知（全変更モード）")
            else:
                print(f"  -> [{name}] 変更なし")
    else:
        seen_count = migrate_last_value_to_seen(conn, site_id, last_value)
        existing_rows = cur.execute(
            """
            SELECT item_key, COALESCE(in_stock, -1), price, COALESCE(available_variants, ''),
                   COALESCE(title, ''), COALESCE(image_url, ''), COALESCE(price_currency, '')
            FROM seen_items WHERE site_id = ?
            """,
            (site_id,),
        ).fetchall()

        existing_map: dict[str, dict] = {}
        for raw_key, old_stock, old_price, old_vars_raw, old_title, old_img, old_currency in existing_rows:
            info = {
                "raw_key": raw_key,
                "in_stock": old_stock,
                "price": old_price,
                "price_currency": (old_currency or "").strip().upper(),
                "available_variants_raw": old_vars_raw or "",
                "title": old_title or "",
                "image_url": old_img or "",
            }
            existing_map[raw_key] = info
            existing_map.setdefault(normalize_item_url(raw_key), info)

        if seen_count == 0:
            insert_rows = []
            for k, it in new_items.items():
                avail_json = json.dumps(it.get("available_variants") or [], ensure_ascii=False) if it.get("variants_tracked") else ""
                insert_rows.append((
                    site_id, k, (it.get("title") or "")[:200], now_str,
                    it.get("in_stock", -1), it.get("price"),
                    detect_price_currency(it.get("price_text") or ""),
                    avail_json, it.get("image_url") or "", now_str,
                ))
            cur.executemany(
                """
                INSERT OR IGNORE INTO seen_items
                (site_id, item_key, title, first_seen, in_stock, price, price_currency, available_variants, image_url, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                insert_rows,
            )
            print(f"  -> [{name}] ベースライン登録（{len(new_items)}件を既出として記録）")
            send_discord(
                f"👀 **監視を開始しました: {name}**\n"
                f"現在 {len(new_items)} 件を基準登録しました。以降の新商品追加・再入荷・値下げを通知します。\n"
                f"URL: <{url}>",
                webhook_url=normal_wh,
            )
        else:
            filter_kws = parse_keywords(raw_filter_kw) or parse_keywords(DEFAULT_FILTER_KEYWORDS)
            priority_kws = merge_keywords(DEFAULT_PRIORITY_KEYWORDS, raw_priority_kw)
            exclude_kws = merge_keywords(DEFAULT_EXCLUDE_KEYWORDS, raw_exclude_kw)

            normal_events: dict[str, list[dict]] = {"new": [], "restock": [], "price_drop": []}
            priority_events: dict[str, list[dict]] = {"new": [], "restock": [], "price_drop": []}

            new_insert_rows = []
            update_rows = []
            skipped_currency_drops = 0

            for k, it in new_items.items():
                avail_list = it.get("available_variants") or []
                avail_json = json.dumps(avail_list, ensure_ascii=False) if it.get("variants_tracked") else ""
                new_stock = it.get("in_stock", -1)
                new_price = it.get("price")
                new_currency = detect_price_currency(it.get("price_text") or "")
                old_info = existing_map.get(k)

                if old_info is None:
                    new_insert_rows.append((
                        site_id, k, (it.get("title") or "")[:200], now_str,
                        new_stock, new_price, new_currency, avail_json, it.get("image_url") or "", now_str,
                    ))
                    if notify_sold_out_new == 0 and new_stock == 0:
                        continue

                    allowed, matched_prio = evaluate_item_keywords(it, filter_kws, priority_kws, exclude_kws)
                    if allowed:
                        target_bucket = priority_events if matched_prio else normal_events
                        target_bucket["new"].append({
                            "item": it,
                            "detail": "",
                            "matched_priority": matched_prio,
                        })
                else:
                    old_stock = old_info["in_stock"]
                    old_price = old_info["price"]
                    old_currency = old_info.get("price_currency", "")
                    old_vars_raw = old_info["available_variants_raw"]

                    if old_stock != -1 and notify_restock:
                        restock_detail = ""
                        if old_stock == 0 and new_stock == 1:
                            restock_detail = "売り切れ ➡️ 在庫復活"
                        elif it.get("variants_tracked") and old_vars_raw != "":
                            try:
                                old_vars = set(json.loads(old_vars_raw))
                            except Exception:
                                old_vars = set()
                            revived = [v for v in avail_list if v not in old_vars]
                            if revived:
                                restock_detail = f"サイズ/種別 再入荷: {', '.join(revived[:8])}"

                        if restock_detail:
                            allowed, matched_prio = evaluate_item_keywords(it, filter_kws, priority_kws, exclude_kws)
                            if allowed:
                                target_bucket = priority_events if matched_prio else normal_events
                                target_bucket["restock"].append({
                                    "item": it,
                                    "detail": restock_detail,
                                    "matched_priority": matched_prio,
                                })

                        if new_stock != 0:
                            valid_drop, skip_reason = is_valid_price_drop(
                                old_price, new_price, old_currency, new_currency
                            )
                            if skip_reason in ("currency_mismatch", "extreme_drop"):
                                skipped_currency_drops += 1
                            elif valid_drop:
                                drop_pct = (old_price - new_price) / old_price * 100
                                price_ref = it.get("price_text") or ""
                                drop_detail = (
                                    f"{format_price_value(old_price, price_ref)} ➡️ "
                                    f"{format_price_value(new_price, price_ref)} (-{drop_pct:.1f}%)"
                                )
                                allowed, matched_prio = evaluate_item_keywords(it, filter_kws, priority_kws, exclude_kws)
                                if allowed:
                                    target_bucket = priority_events if matched_prio else normal_events
                                    target_bucket["price_drop"].append({
                                        "item": it,
                                        "detail": drop_detail,
                                        "matched_priority": matched_prio,
                                    })

                    if it.get("unlisted"):
                        effective_title = old_info["title"] or it.get("title") or ""
                        effective_price = new_price if new_price is not None else old_info["price"]
                        effective_currency = new_currency or old_currency
                        effective_image = it.get("image_url") or old_info["image_url"] or ""
                        it["title"] = effective_title
                        it["image_url"] = effective_image
                    else:
                        effective_title = (it.get("title") or "")[:200]
                        effective_price = new_price
                        effective_currency = new_currency
                        effective_image = it.get("image_url") or ""

                    update_rows.append((
                        effective_title[:200],
                        new_stock,
                        effective_price,
                        effective_currency,
                        avail_json,
                        effective_image,
                        now_str,
                        site_id,
                        old_info["raw_key"],
                    ))

            if new_insert_rows:
                cur.executemany(
                    """
                    INSERT OR IGNORE INTO seen_items
                    (site_id, item_key, title, first_seen, in_stock, price, price_currency, available_variants, image_url, last_seen)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    new_insert_rows,
                )
            if update_rows:
                cur.executemany(
                    """
                    UPDATE seen_items
                    SET title = ?, in_stock = ?, price = ?, price_currency = ?, available_variants = ?, image_url = ?, last_seen = ?
                    WHERE site_id = ? AND item_key = ?
                    """,
                    update_rows,
                )

            if skipped_currency_drops > 0:
                print(
                    f"  -> [{name}] 通貨表記切替/異常下落のため値下げ通知をスキップ "
                    f"({skipped_currency_drops}件)"
                )

            prio_embeds = []
            for etype in ("new", "restock", "price_drop"):
                if priority_events[etype]:
                    prio_embeds.extend(build_item_embeds(etype, name, url, priority_events[etype], is_priority=True))
            if prio_embeds:
                mention_prefix = f"{PRIORITY_MENTION} " if PRIORITY_MENTION else ""
                send_discord_embeds(
                    prio_embeds,
                    content=f"{mention_prefix}🚨 **優先キーワード一致: {name}**",
                    webhook_url=priority_wh,
                )

            norm_embeds = []
            for etype in ("new", "restock", "price_drop"):
                if normal_events[etype]:
                    norm_embeds.extend(build_item_embeds(etype, name, url, normal_events[etype], is_priority=False))
            if norm_embeds:
                send_discord_embeds(norm_embeds, webhook_url=normal_wh)

            total_events = sum(len(v) for v in priority_events.values()) + sum(len(v) for v in normal_events.values())
            if total_events > 0:
                print(
                    f"  -> [{name}] 通知送信: 新着={len(normal_events['new']) + len(priority_events['new'])}, "
                    f"再入荷={len(normal_events['restock']) + len(priority_events['restock'])}, "
                    f"値下げ={len(normal_events['price_drop']) + len(priority_events['price_drop'])}"
                )
            else:
                print(f"  -> [{name}] 新着・再入荷なし（取得 {len(new_items)} 件 / 既出累計 {len(existing_rows) + len(new_insert_rows)} 件）")

    # 2-d) スナップショットと最終チェック時刻・ETagを更新
    snap_json = json.dumps(items_to_snapshot(new_items), ensure_ascii=False)
    cur.execute(
        """
        UPDATE sites
        SET last_value = ?, fail_count = 0, last_repair_attempt = 0, last_error = '', last_checked = ?, etag = ?, last_modified = ?
        WHERE id = ?
        """,
        (snap_json, time.time(), res.get("etag") or "", res.get("last_modified") or "", site_id),
    )
    conn.commit()


def check_all(force: bool = False, http_only: bool = False) -> None:
    if not db.is_postgres() and not os.path.exists(DB_FILE):
        print(f"データベース '{DB_FILE}' が見つかりません。先に管理画面を起動して登録してください。")
        return

    conn = connect_db(DB_FILE)
    try:
        prepare_db(conn)
        cur = conn.cursor()
        rows = cur.execute(
            """
            SELECT id, site_name, url, selector, last_value,
                   COALESCE(timeout_ms, 10000), COALESCE(interval_sec, 600),
                   COALESCE(last_checked, 0), COALESCE(fail_count, 0),
                   COALESCE(mode, 'new_only'),
                   COALESCE(filter_keywords, ''), COALESCE(priority_keywords, ''),
                   COALESCE(exclude_keywords, ''), COALESCE(notify_restock, 1),
                   COALESCE(notify_sold_out_new, 0), COALESCE(webhook_url, ''),
                   COALESCE(priority_webhook_url, ''), COALESCE(etag, ''),
                   COALESCE(last_modified, ''), COALESCE(last_repair_attempt, 0),
                   COALESCE(last_error, ''), COALESCE(paused, 0)
            FROM sites
            ORDER BY id ASC
            """
        ).fetchall()

        now = time.time()
        due_targets = [
            r for r in rows
            if int(r[21] or 0) == 0
            and (force or (now - r[7] >= effective_check_interval(r[6], r[8], r[20])))
        ]
        if not due_targets:
            return

        print(f"--- 監視開始（対象 {len(due_targets)}/{len(rows)} 件）{datetime.now():%Y-%m-%d %H:%M:%S} ---")

        seen_counts_by_site = {
            r[0]: cur.execute("SELECT COUNT(*) FROM seen_items WHERE site_id = ?", (r[0],)).fetchone()[0]
            for r in due_targets
        }

        fast_http_markers = (SHOPIFY_MARKER, ACRNM_MARKER)
        fast_http_targets = [r for r in due_targets if (r[3] or "").strip() in fast_http_markers]
        playwright_targets = [r for r in due_targets if (r[3] or "").strip() not in fast_http_markers]

        now_str = datetime.now().isoformat(timespec="seconds")
        deferred_fast_repairs: list[tuple[tuple, dict, bool]] = []

        # 1) 高速HTTP組（Shopify JSON / ACRONYM直接）を並列取得し、Playwrightを待たずに即通知・DB更新
        if fast_http_targets:
            fast_results: dict[int, dict] = {}
            with ThreadPoolExecutor(max_workers=min(SHOPIFY_MAX_WORKERS, max(1, len(fast_http_targets)))) as executor:
                futures = [
                    executor.submit(_fetch_fast_http_task, r, seen_counts_by_site.get(r[0], 0) > 0)
                    for r in fast_http_targets
                ]
                for fut in as_completed(futures):
                    sid, res = fut.result()
                    fast_results[sid] = res

            for r in fast_http_targets:
                sid = r[0]
                fail_count = r[8]
                mode = r[9]
                last_repair_attempt = r[19]
                res = fast_results.get(sid, {"status": "error", "error": "取得結果なし"})
                if res.get("status") not in ("ok", "not_modified"):
                    should_repair, is_daily_retry = _should_attempt_auto_repair(
                        fail_count + 1, last_repair_attempt, mode, now,
                        fetch_err=res.get("error") or "",
                    )
                else:
                    should_repair, is_daily_retry = False, False

                if should_repair:
                    deferred_fast_repairs.append((r, res, is_daily_retry))
                else:
                    _process_site_result(conn, cur, r, res, None, now_str)

        # 2) Playwright組を単一ブラウザで巡回（1件ごとに即判定・通知）
        if http_only:
            if playwright_targets:
                print(f"[http-only] Playwright対象 {len(playwright_targets)} 件をスキップしました。")
        elif playwright_targets:
            if sync_playwright is None:
                print("[警告] Playwrightが未インストールのため、CSSセレクタ監視対象をスキップしました。")
            else:
                p_ctx = sync_playwright().start()
                browser, context = launch_browser(p_ctx)
                try:
                    for r in playwright_targets:
                        site_id, name, url, selector, _, timeout_ms, _, _, fail_count, mode = r[:10]
                        last_repair_attempt = r[19]
                        selector = (selector or "").strip()
                        print(f"[{name}] 確認中... ({selector})")
                        page = context.new_page()
                        try:
                            pw_items = fetch_items_playwright(page, url, selector, timeout_ms)
                            pw_res = {"status": "ok", "items": pw_items, "etag": "", "last_modified": "", "error": ""}
                        except Exception as e:
                            pw_res = {"status": "error", "items": {}, "etag": "", "last_modified": "", "error": str(e)}
                        finally:
                            page.close()

                        rep = None
                        should_repair, is_daily_retry = (
                            _should_attempt_auto_repair(
                                fail_count + 1, last_repair_attempt, mode, now,
                                fetch_err=pw_res.get("error") or "",
                            )
                            if pw_res["status"] == "error"
                            else (False, False)
                        )
                        if should_repair:
                            if is_daily_retry:
                                print(f"  -> [{name}] 失敗継続中のためGemini定期自動修復を再試行中...")
                            else:
                                print(f"  -> [{name}] Geminiによるセレクタ自動修復を試行中...")
                            try:
                                rep = detect_selector_with_gemini(url, timeout_ms, context=context)
                            except Exception as repair_e:
                                rep = {"ok": False, "error": str(repair_e)}

                        _process_site_result(
                            conn, cur, r, pw_res, rep, now_str,
                            repair_attempted=should_repair, is_daily_retry=is_daily_retry,
                        )
                finally:
                    browser.close()
                    p_ctx.stop()

        # 3) 高速HTTP組で自動修復閾値に達したもの（Playwrightブラウザ終了後に安全に実行）
        if http_only:
            if deferred_fast_repairs:
                print(f"[http-only] 自動修復候補 {len(deferred_fast_repairs)} 件は次回Playwright巡回に委ねます。")
        else:
            for r, res, is_daily_retry in deferred_fast_repairs:
                _, name, url, _, _, timeout_ms = r[:6]
                if is_daily_retry:
                    print(f"  -> [{name}] HTTP取得失敗継続中のためGemini定期自動修復を再試行中...")
                else:
                    print(f"  -> [{name}] HTTP取得失敗のためGemini自動修復を試行中...")
                try:
                    rep = detect_selector_with_gemini(url, timeout_ms)
                except Exception as repair_e:
                    rep = {"ok": False, "error": str(repair_e)}
                _process_site_result(
                    conn, cur, r, res, rep, now_str,
                    repair_attempted=True, is_daily_retry=is_daily_retry,
                )

        print("--- 監視完了 ---")
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--once", action="store_true",
        help="監視間隔を無視して全サイトを1回チェックして終了",
    )
    parser.add_argument(
        "--due", action="store_true",
        help="監視間隔を過ぎたサイトのみ1回チェックして終了（GitHub Actions定期実行用）",
    )
    parser.add_argument(
        "--http-only", action="store_true",
        help="高速HTTP（Shopify JSON / ACRONYM直接）のみ実行し、Playwright対象をスキップ",
    )
    args = parser.parse_args()

    if args.once:
        check_all(force=True, http_only=args.http_only)
    elif args.due:
        check_all(force=False, http_only=args.http_only)
    else:
        print("👀 常時監視を開始します（各サイトの監視間隔に従って巡回 / 停止: Ctrl+C）")
        try:
            while True:
                try:
                    check_all(force=False, http_only=args.http_only)
                except Exception as e:
                    print(f"[エラー] 巡回中に問題が発生しました: {e}")
                time.sleep(LOOP_TICK_SEC)
        except KeyboardInterrupt:
            print("\n監視を停止しました。")
