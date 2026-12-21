"""
海外ファッション・スニーカー系主要メディア RSS / 最新記事監視スクリプト

主な機能:
  - 7メディア対応（RSS 6件 ＋ House of Heat __NEXT_DATA__ 抽出アダプタ）
  - キーワードフィルタ（大文字・小文字無視、短い除外語は単語境界マッチ、メディア別 keyword / all 切替）
  - 重複通知防止（Supabase PostgreSQL / ローカル SQLite デュアル対応）
  - deep-translator による英語タイトルの日本語自動翻訳（失敗時は英語原文のみにフォールバック）
  - RSS内画像抽出 ＋ 記事ページ og:image フォールバック（Highsnobiety / Sneaker Bar Detroit 対応）
  - Discord Embed 通知（JST日時・一致キーワード・StockX / スニーカーダンク 相場検索リンク付き・429リトライ）

使い方:
  初回既読登録（通知なし）: python rss_monitor/monitor.py --init
  1回チェック:              python rss_monitor/monitor.py --once
  テスト送信（1件・未記録）: python rss_monitor/monitor.py --test
  常駐監視（デフォルト10分）: python rss_monitor/monitor.py
"""

from __future__ import annotations

import argparse
from calendar import timegm
from contextlib import closing
from datetime import datetime, timedelta, timezone
import html
import json
import os
import re
import sys
import time
from typing import Any
from urllib.parse import parse_qsl, quote_plus, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup
import feedparser
import requests

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

try:
    from deep_translator import GoogleTranslator, MyMemoryTranslator
except ImportError:
    GoogleTranslator = None
    MyMemoryTranslator = None

RSS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(RSS_DIR)
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

if load_dotenv is not None:
    load_dotenv(os.path.join(RSS_DIR, ".env"), override=False)
    load_dotenv(os.path.join(ROOT_DIR, ".env"), override=False)

import db

CONFIG_PATH = os.path.join(RSS_DIR, "config.json")
LOCAL_DB_FILE = os.path.join(RSS_DIR, "rss_seen.db")
JST = timezone(timedelta(hours=9))

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ja;q=0.7",
}

RSS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.5",
    "Accept-Language": "en-US,en;q=0.9",
}

RSS_READER_HEADERS = {
    "User-Agent": "Feedly/1.0 (+http://www.feedly.com/fetcher.html)",
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.5",
    "Accept-Language": "en-US,en;q=0.9",
}

HYPEBEAST_FOOTWEAR_CAT_ID = 1413

TRACKING_QUERY_PREFIXES = ("utm_",)
TRACKING_QUERY_EXACT = {
    "fbclid", "gclid", "yclid", "msclkid", "ref", "source", "mc_cid", "mc_eid",
}

NOISE_PHRASES_RE = re.compile(
    r"\b("
    r"official\s+look(?:\s+at)?|"
    r"first\s+look(?:\s+at)?|"
    r"closer\s+look(?:\s+at)?|"
    r"detailed\s+look(?:\s+at)?|"
    r"release\s+date(?:s)?|"
    r"where\s+to\s+buy|"
    r"how\s+to\s+buy|"
    r"here'?s?\s+when|"
    r"new\s+images(?:\s+of)?|"
    r"is\s+releasing|"
    r"drops?\s+(?:this|next)\s+\w+|"
    r"unveils?|teases?|reveals?|announces?|confirms?"
    r")\b",
    re.IGNORECASE,
)


def get_webhook_url() -> str:
    return (
        (os.environ.get("DISCORD_RSS_WEBHOOK_URL") or "").strip()
        or (os.environ.get("DISCORD_WEBHOOK_URL") or "").strip()
    )


def load_config(path: str = CONFIG_PATH) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def normalize_article_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url or not url.startswith(("http://", "https://")):
        return url
    parsed = urlparse(url)
    kept_q = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith(TRACKING_QUERY_PREFIXES)
        and k.lower() not in TRACKING_QUERY_EXACT
    ]
    path = parsed.path.rstrip("/") or "/"
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            path,
            "",
            urlencode(kept_q),
            "",
        )
    )


def make_article_key(url: str, guid: str = "") -> str:
    norm = normalize_article_url(url)
    if norm and norm.startswith(("http://", "https://")):
        return norm
    return (guid or norm or "").strip()


def _clean_text(raw: str) -> str:
    if not raw:
        return ""
    return re.sub(r"\s+", " ", html.unescape(raw)).strip()


def _format_jst(dt: datetime | None) -> str:
    if dt is None:
        return "不明"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(JST).strftime("%Y/%m/%d %H:%M JST")


def _parse_entry_datetime(entry: Any) -> datetime | None:
    for attr in ("published_parsed", "updated_parsed"):
        st = entry.get(attr)
        if st:
            try:
                return datetime.fromtimestamp(timegm(st), tz=timezone.utc)
            except Exception:
                pass
    raw_date = entry.get("published") or entry.get("updated") or ""
    if raw_date:
        return _parse_iso_datetime(str(raw_date))
    return None


def _parse_iso_datetime(raw: str) -> datetime | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _extract_image_from_entry(entry: Any, base_url: str = "") -> str:
    # 1. media:content / media:thumbnail
    for key in ("media_content", "media_thumbnail"):
        items = entry.get(key) or []
        if isinstance(items, list):
            for it in items:
                u = (it.get("url") or "").strip() if isinstance(it, dict) else ""
                if u.startswith(("http://", "https://")):
                    return u

    # 2. enclosures
    for enc in entry.get("enclosures") or []:
        if not isinstance(enc, dict):
            continue
        enc_type = (enc.get("type") or "").lower()
        u = (enc.get("href") or enc.get("url") or "").strip()
        if u.startswith(("http://", "https://")) and (
            enc_type.startswith("image/") or re.search(r"\.(?:jpg|jpeg|png|webp)(?:\?|$)", u, re.I)
        ):
            return u

    # 3. content:encoded / summary HTML 内の <img>
    html_blobs: list[str] = []
    for c in entry.get("content") or []:
        if isinstance(c, dict) and c.get("value"):
            html_blobs.append(str(c["value"]))
    if entry.get("summary"):
        html_blobs.append(str(entry["summary"]))
    if entry.get("description"):
        html_blobs.append(str(entry["description"]))

    for blob in html_blobs:
        if "<img" not in blob.lower():
            continue
        soup = BeautifulSoup(blob, "html.parser")
        for img in soup.find_all("img"):
            raw_src = (
                img.get("src")
                or img.get("data-src")
                or img.get("data-lazy-src")
                or ""
            ).strip()
            if not raw_src or raw_src.startswith("data:"):
                continue
            full_url = urljoin(base_url, raw_src) if base_url else raw_src
            if full_url.startswith(("http://", "https://")):
                return full_url
    return ""


def extract_og_image(article_url: str, timeout_sec: int = 10) -> str:
    """RSSに画像が含まれないメディア（Highsnobiety / SBD等）向けの og:image 補完。"""
    if not article_url or not article_url.startswith(("http://", "https://")):
        return ""
    try:
        res = requests.get(
            article_url,
            headers={**HTTP_HEADERS, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"},
            timeout=timeout_sec,
        )
        if res.status_code != 200:
            return ""
        soup = BeautifulSoup(res.text[:150000], "html.parser")
        meta = (
            soup.find("meta", property="og:image")
            or soup.find("meta", attrs={"name": "og:image"})
            or soup.find("meta", attrs={"name": "twitter:image"})
            or soup.find("meta", property="twitter:image")
        )
        if meta and meta.get("content"):
            img = urljoin(article_url, str(meta["content"]).strip())
            if img.startswith(("http://", "https://")):
                return img
    except Exception:
        return ""
    return ""


def _parse_feed_entries(
    content: bytes,
    feed_url: str,
    strip_source_suffix: str = "",
    max_items: int | None = None,
) -> list[dict[str, Any]]:
    parsed = feedparser.parse(content)
    entries = parsed.entries or []
    if max_items is not None:
        entries = entries[:max_items]
    articles: list[dict[str, Any]] = []
    suffix_low = strip_source_suffix.lower()
    for entry in entries:
        title = _clean_text(str(entry.get("title") or ""))
        if strip_source_suffix and title.lower().endswith(suffix_low):
            title = title[: -len(strip_source_suffix)].strip()
        link = str(entry.get("link") or "").strip()
        guid = str(entry.get("id") or entry.get("guid") or "").strip()
        if not title or (not link and not guid):
            continue
        tags = []
        for t in entry.get("tags") or []:
            term = t.get("term") if isinstance(t, dict) else str(t)
            if term:
                tags.append(_clean_text(str(term)))
        dt = _parse_entry_datetime(entry)
        img = _extract_image_from_entry(entry, base_url=link or feed_url)
        articles.append(
            {
                "article_key": make_article_key(link, guid),
                "title": title,
                "url": link or guid,
                "guid": guid,
                "image_url": img,
                "tags": tags,
                "published_dt": dt,
                "published_at": _format_jst(dt),
            }
        )
    return articles


def _fetch_hypebeast_wp_json(feed_url: str, timeout_sec: int = 15) -> list[dict[str, Any]]:
    is_footwear = "/footwear" in (feed_url or "").lower()
    if is_footwear:
        api_url = (
            f"https://hypebeast.com/wp-json/wp/v2/posts"
            f"?per_page=20&categories={HYPEBEAST_FOOTWEAR_CAT_ID}&_embed=wp:featuredmedia"
        )
    else:
        api_url = "https://hypebeast.com/wp-json/wp/v2/posts?per_page=20&_embed=wp:featuredmedia"

    res = requests.get(
        api_url,
        headers={
            "User-Agent": RSS_HEADERS["User-Agent"],
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
        },
        timeout=timeout_sec,
    )
    res.raise_for_status()
    posts = res.json()
    if not isinstance(posts, list):
        raise ValueError("Hypebeast WP-JSON レスポンスが配列ではありません")

    articles: list[dict[str, Any]] = []
    for p in posts:
        if not isinstance(p, dict):
            continue
        title_raw = (p.get("title") or {}).get("rendered") if isinstance(p.get("title"), dict) else ""
        title = _clean_text(BeautifulSoup(str(title_raw or ""), "html.parser").get_text())
        link = str(p.get("link") or "").strip()
        guid = str(p.get("id") or "")
        if not title or not link:
            continue

        img_url = ""
        embedded = p.get("_embedded") if isinstance(p.get("_embedded"), dict) else {}
        media_list = embedded.get("wp:featuredmedia") if isinstance(embedded.get("wp:featuredmedia"), list) else []
        if media_list and isinstance(media_list[0], dict):
            cand = str(media_list[0].get("source_url") or "").strip()
            if cand.startswith(("http://", "https://")):
                img_url = cand
        if not img_url:
            content_html = (p.get("content") or {}).get("rendered") if isinstance(p.get("content"), dict) else ""
            if content_html and "<img" in str(content_html).lower():
                soup = BeautifulSoup(str(content_html), "html.parser")
                img_el = soup.find("img")
                if img_el:
                    raw_src = (img_el.get("src") or img_el.get("data-src") or "").strip()
                    if raw_src.startswith(("http://", "https://")):
                        img_url = raw_src

        raw_date = str(p.get("date_gmt") or p.get("date") or "").strip()
        dt = _parse_iso_datetime(raw_date)
        tags = ["Footwear"] if is_footwear else []
        articles.append(
            {
                "article_key": make_article_key(link, guid),
                "title": title,
                "url": link,
                "guid": guid,
                "image_url": img_url,
                "tags": tags,
                "published_dt": dt,
                "published_at": _format_jst(dt),
            }
        )
    return articles


def _fetch_hypebeast_google_news_rss(feed_url: str, timeout_sec: int = 15) -> list[dict[str, Any]]:
    is_footwear = "/footwear" in (feed_url or "").lower()
    if is_footwear:
        gn_url = (
            "https://news.google.com/rss/search?"
            "q=site:hypebeast.com+footwear+OR+sneaker+OR+nike+OR+jordan+when:2d&hl=en-US&gl=US&ceid=US:en"
        )
    else:
        gn_url = (
            "https://news.google.com/rss/search?"
            "q=site:hypebeast.com+when:2d&hl=en-US&gl=US&ceid=US:en"
        )

    res = requests.get(gn_url, headers=RSS_HEADERS, timeout=timeout_sec)
    res.raise_for_status()
    return _parse_feed_entries(
        res.content,
        gn_url,
        strip_source_suffix=" - Hypebeast",
        max_items=25,
    )


def fetch_rss_articles(url: str, timeout_sec: int = 15) -> list[dict[str, Any]]:
    is_hypebeast = "hypebeast.com" in (urlparse(url).netloc or "").lower()
    last_exc: Exception | None = None

    # Stage 1: 通常RSS（text/htmlを含めないAcceptでWAFチャレンジを回避）
    # Stage 2: RSSリーダーUA（Feedly）で再試行
    for stage_label, hdrs in (("direct_rss", RSS_HEADERS), ("feedly_ua", RSS_READER_HEADERS)):
        try:
            res = requests.get(url, headers=hdrs, timeout=timeout_sec)
            res.raise_for_status()
            articles = _parse_feed_entries(res.content, url)
            if articles:
                if stage_label != "direct_rss":
                    print(f"  [フォールバック: Feedly UA] {len(articles)}件取得")
                return articles
            ct = (res.headers.get("content-type") or "").split(";")[0]
            print(
                f"  [RSS診断] stage={stage_label} status={res.status_code} "
                f"ct={ct} bytes={len(res.content)} entries=0"
            )
        except Exception as exc:
            last_exc = exc
            print(f"  [RSS診断] stage={stage_label} error={exc}")

    # Stage 3 & 4: Hypebeast 向けフォールバック（WP-JSON → Google News RSS）
    if is_hypebeast:
        try:
            articles = _fetch_hypebeast_wp_json(url, timeout_sec=timeout_sec)
            if articles:
                print(f"  [フォールバック: WP-JSON] {len(articles)}件取得")
                return articles
            print("  [RSS診断] stage=wp_json entries=0")
        except Exception as exc:
            last_exc = exc
            print(f"  [RSS診断] stage=wp_json error={exc}")

        try:
            articles = _fetch_hypebeast_google_news_rss(url, timeout_sec=timeout_sec)
            if articles:
                print(f"  [フォールバック: Google News RSS] {len(articles)}件取得")
                return articles
            print("  [RSS診断] stage=google_news entries=0")
        except Exception as exc:
            last_exc = exc
            print(f"  [RSS診断] stage=google_news error={exc}")

    if last_exc is not None:
        raise last_exc
    return []


def fetch_houseofheat_articles(url: str = "https://houseofheat.co/", timeout_sec: int = 15) -> list[dict[str, Any]]:
    """
    House of Heat は公式RSS非対応のため、トップページの Next.js __NEXT_DATA__ から最新記事を抽出する。
    """
    res = requests.get(
        url,
        headers={**HTTP_HEADERS, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"},
        timeout=timeout_sec,
    )
    res.raise_for_status()
    soup = BeautifulSoup(res.text, "html.parser")
    script = soup.find("script", id="__NEXT_DATA__")
    if not script or not script.string:
        raise ValueError("House of Heat の __NEXT_DATA__ が見つかりませんでした")

    data = json.loads(script.string)
    page_data = data.get("props", {}).get("pageProps", {}).get("data", {}).get("page", {})
    slices = page_data.get("slices") or []

    collected: list[dict[str, Any]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("_type") == "page" and node.get("slug") and node.get("title"):
                collected.append(node)
                return
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for v in node:
                _walk(v)

    _walk(slices)

    seen_ids: set[str] = set()
    articles: list[dict[str, Any]] = []
    for art in collected:
        aid = str(art.get("_id") or art.get("slug") or "")
        if not aid or aid in seen_ids:
            continue
        seen_ids.add(aid)

        title = _clean_text(str(art.get("title") or ""))
        slug = str(art.get("slug") or "").strip("/")
        brand_obj = art.get("brand") if isinstance(art.get("brand"), dict) else {}
        brand_slug = str(brand_obj.get("slug") or "").strip("/")
        brand_title = str(brand_obj.get("title") or "").strip()

        if brand_slug and slug:
            article_url = f"https://houseofheat.co/{brand_slug}/{slug}"
        elif slug:
            article_url = f"https://houseofheat.co/{slug}"
        else:
            continue

        img_url = ""
        featured = art.get("featuredImages") or []
        if featured and isinstance(featured[0], dict):
            asset = featured[0].get("asset") or {}
            if isinstance(asset, dict):
                cand = str(asset.get("url") or "").strip()
                if cand.startswith(("http://", "https://")):
                    img_url = cand

        tags = [brand_title] if brand_title else []
        for t in art.get("tags") or []:
            if isinstance(t, dict) and t.get("title"):
                tags.append(str(t["title"]))
            elif isinstance(t, str):
                tags.append(t)

        dt = _parse_iso_datetime(str(art.get("publishedDate") or ""))
        articles.append(
            {
                "article_key": make_article_key(article_url, aid),
                "title": title,
                "url": article_url,
                "guid": aid,
                "image_url": img_url,
                "tags": tags,
                "published_dt": dt,
                "published_at": _format_jst(dt),
            }
        )
    return articles


def fetch_feed_articles(feed: dict[str, Any], timeout_sec: int = 15) -> list[dict[str, Any]]:
    source_type = (feed.get("source_type") or "rss").strip().lower()
    url = (feed.get("url") or "").strip()
    if source_type == "houseofheat_next":
        return fetch_houseofheat_articles(url or "https://houseofheat.co/", timeout_sec=timeout_sec)
    return fetch_rss_articles(url, timeout_sec=timeout_sec)


def _keyword_matches(text: str, keyword: str) -> bool:
    kw = (keyword or "").strip()
    if not kw:
        return False
    text_low = text.lower()
    kw_low = kw.lower()
    # 3文字以下の英数字キーワード（GS, OG 等）は誤爆防止のため単語境界で判定
    if len(kw_low) <= 3 and re.fullmatch(r"[a-z0-9]+", kw_low):
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(kw_low)}(?![a-z0-9])", text_low))
    return kw_low in text_low


def match_article_keywords(
    title: str,
    tags: list[str] | None,
    include_keywords: list[str],
    exclude_keywords: list[str],
    filter_mode: str = "keyword",
) -> tuple[bool, list[str]]:
    """
    戻り値: (通知対象かどうか, 一致した include_keywords リスト)
    """
    haystack = " ".join([title or ""] + list(tags or []))

    for ex in exclude_keywords or []:
        if _keyword_matches(haystack, ex):
            return False, []

    matched = [kw for kw in (include_keywords or []) if _keyword_matches(haystack, kw)]
    mode = (filter_mode or "keyword").strip().lower()
    if mode == "all":
        return True, matched
    return (len(matched) > 0), matched


def translate_to_ja(title: str) -> str:
    """
    英語タイトルを日本語に自動翻訳する。
    1. deep-translator の GoogleTranslator
    2. 失敗・レート制限時は MyMemoryTranslator へフォールバック
    3. どちらも失敗した場合は空文字を返し、呼び出し側で英語原文のみ通知する
    """
    src = (title or "").strip()
    if not src:
        return ""
    if GoogleTranslator is not None:
        try:
            translated = GoogleTranslator(source="auto", target="ja").translate(src)
            cleaned = _clean_text(str(translated or ""))
            if cleaned and cleaned.lower() != src.lower():
                return cleaned
        except Exception as exc:
            print(f"  [Google翻訳スキップ] {exc}")
    if MyMemoryTranslator is not None:
        try:
            translated = MyMemoryTranslator(source="en-US", target="ja-JP").translate(src)
            cleaned = _clean_text(str(translated or ""))
            if cleaned:
                return cleaned
        except Exception as exc:
            print(f"  [MyMemory翻訳スキップ] {exc}")
    return ""


def build_market_links(title: str) -> tuple[str, str, str]:
    """英語タイトルから不要語句を除いた検索クエリと StockX / スニーカーダンク URL を生成。"""
    cleaned = NOISE_PHRASES_RE.sub(" ", title or "")
    cleaned = re.sub(r"[“”\"'‘’`´•|:;!?,()\[\]{}]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    query = cleaned[:60].strip() if cleaned else (title or "")[:60].strip()
    encoded = quote_plus(query)
    stockx_url = f"https://stockx.com/search?s={encoded}"
    snkrdunk_url = f"https://snkrdunk.com/search/result?keyword={encoded}"
    return query, stockx_url, snkrdunk_url


def build_discord_embed(
    feed_name: str,
    color: int,
    article: dict[str, Any],
    title_ja: str,
    matched_keywords: list[str],
    is_test: bool = False,
) -> dict[str, Any]:
    title_en = article["title"]
    url = article["url"]
    _, stockx_url, snkrdunk_url = build_market_links(title_en)

    embed_title = (title_ja or title_en)[:250]
    desc_lines = []
    if title_ja and title_ja != title_en:
        desc_lines.append(f"**原文:** {title_en}")
    if matched_keywords:
        desc_lines.append(f"**一致キーワード:** {', '.join(matched_keywords)}")
    else:
        desc_lines.append("**一致キーワード:** 全件通知モード")
    desc_lines.append(f"**公開日時:** {article.get('published_at') or '不明'}")
    desc_lines.append(f"🔗 [記事を読む]({url})")
    desc_lines.append(
        f"💹 **相場チェック:** [StockXで検索]({stockx_url}) ｜ [スニーカーダンクで検索]({snkrdunk_url})"
    )

    author_name = f"📰 {feed_name}" + (" [テスト送信]" if is_test else "")
    embed: dict[str, Any] = {
        "author": {"name": author_name[:256]},
        "title": embed_title,
        "url": url if url.startswith(("http://", "https://")) else None,
        "description": "\n".join(desc_lines)[:3800],
        "color": int(color or 3447003),
    }
    if not embed["url"]:
        embed.pop("url")

    img_url = (article.get("image_url") or "").strip()
    if img_url.startswith(("http://", "https://")):
        embed["image"] = {"url": img_url}

    return embed


def send_discord_embed(embed: dict[str, Any], webhook_url: str, max_retries: int = 3) -> bool:
    if not webhook_url:
        print("[エラー] DISCORD_RSS_WEBHOOK_URL（または DISCORD_WEBHOOK_URL）が未設定です", file=sys.stderr)
        return False
    payload = {"embeds": [embed]}
    for attempt in range(1, max_retries + 1):
        try:
            res = requests.post(webhook_url, json=payload, timeout=15)
            if res.status_code in (200, 204):
                return True
            if res.status_code == 429:
                try:
                    wait_sec = float(res.json().get("retry_after", 2.0)) + 0.5
                except Exception:
                    wait_sec = 2.5
                print(f"  [429待機] {wait_sec:.1f}秒待機してリトライ ({attempt}/{max_retries})")
                time.sleep(min(wait_sec, 15.0))
                continue
            print(
                f"  [Discord送信エラー] HTTP {res.status_code}: {res.text[:180]}",
                file=sys.stderr,
            )
            return False
        except Exception as exc:
            print(f"  [Discord通信エラー] ({attempt}/{max_retries}) {exc}", file=sys.stderr)
            time.sleep(2.0)
    return False


def _load_runtime_settings(conn: db.DBConnection, file_config: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str], list[str], float, float]:
    """
    - Supabase PostgreSQL モード: DBを正（初回のみ config.json から自動シード）
    - ローカル SQLite モード: config.json を正（編集が即反映される）
    """
    if conn.is_postgres:
        db.seed_rss_from_config(conn, file_config)
        rows = conn.execute(
            """
            SELECT id, name, url, COALESCE(source_type, 'rss'), COALESCE(enabled, 1),
                   COALESCE(filter_mode, 'keyword'), COALESCE(color, 3447003)
            FROM rss_feeds
            ORDER BY id ASC
            """
        ).fetchall()
        feeds = [
            {
                "id": int(r[0]),
                "name": r[1],
                "url": r[2],
                "source_type": r[3],
                "enabled": bool(r[4]),
                "filter_mode": r[5],
                "color": int(r[6] or 3447003),
            }
            for r in rows
        ]
        include_kws = db.get_rss_setting(conn, "include_keywords", file_config.get("include_keywords") or [])
        exclude_kws = db.get_rss_setting(conn, "exclude_keywords", file_config.get("exclude_keywords") or [])
        interval_min = float(db.get_rss_setting(conn, "check_interval_minutes", file_config.get("check_interval_minutes", 10)))
        delay_sec = float(db.get_rss_setting(conn, "discord_delay_sec", file_config.get("discord_delay_sec", 1.5)))
        return feeds, list(include_kws or []), list(exclude_kws or []), interval_min, delay_sec

    feeds = [
        {
            "id": None,
            "name": f.get("name", ""),
            "url": f.get("url", ""),
            "source_type": f.get("source_type", "rss"),
            "enabled": bool(f.get("enabled", True)),
            "filter_mode": f.get("filter_mode", "keyword"),
            "color": int(f.get("color", 3447003)),
        }
        for f in (file_config.get("feeds") or [])
    ]
    return (
        feeds,
        list(file_config.get("include_keywords") or []),
        list(file_config.get("exclude_keywords") or []),
        float(file_config.get("check_interval_minutes", 10)),
        float(file_config.get("discord_delay_sec", 1.5)),
    )


def _mark_article_seen(
    conn: db.DBConnection,
    article_key: str,
    feed_name: str,
    title: str,
    title_ja: str,
    url: str,
    image_url: str,
    matched_kws: list[str],
    published_at: str,
) -> None:
    seen_at = datetime.now(JST).strftime("%Y/%m/%d %H:%M JST")
    conn.execute(
        """
        INSERT OR IGNORE INTO rss_seen_articles
        (article_key, feed_name, title, title_ja, url, image_url, matched_keywords, published_at, seen_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            article_key,
            feed_name,
            title[:500],
            title_ja[:500],
            url[:1000],
            image_url[:1000],
            ", ".join(matched_kws)[:500],
            published_at,
            seen_at,
        ),
    )


def _update_feed_status(conn: db.DBConnection, feed: dict[str, Any], error_msg: str = "") -> None:
    if not conn.is_postgres or not feed.get("id"):
        return
    conn.execute(
        "UPDATE rss_feeds SET last_checked = ?, last_error = ? WHERE id = ?",
        (time.time(), error_msg[:400], int(feed["id"])),
    )
    conn.commit()


def run_check(init_mode: bool = False, db_file: str = LOCAL_DB_FILE) -> dict[str, int]:
    file_config = load_config()
    webhook_url = get_webhook_url()
    if not init_mode and not webhook_url:
        print("[エラー] DISCORD_RSS_WEBHOOK_URL（または DISCORD_WEBHOOK_URL）が未設定です", file=sys.stderr)
        return {"feeds": 0, "seen_added": 0, "notified": 0, "errors": 1}

    mode_label = "初回既読登録 (--init)" if init_mode else "RSSチェック"
    print(f"--- {mode_label} 開始 {datetime.now(JST):%Y-%m-%d %H:%M:%S JST} ---")

    stats = {"feeds": 0, "seen_added": 0, "notified": 0, "errors": 0}
    with closing(db.connect_db(db_file)) as conn:
        db.prepare_db(conn)
        feeds, include_kws, exclude_kws, _, delay_sec = _load_runtime_settings(conn, file_config)
        existing_keys = {
            row[0] for row in conn.execute("SELECT article_key FROM rss_seen_articles").fetchall()
        }

        for feed in feeds:
            if not feed.get("enabled"):
                continue
            stats["feeds"] += 1
            name = feed["name"]
            filter_mode = feed.get("filter_mode", "keyword")
            color = int(feed.get("color", 3447003))
            print(f"[{name}] 取得中... (mode={filter_mode})")
            try:
                articles = fetch_feed_articles(feed)
                _update_feed_status(conn, feed, "")
            except Exception as exc:
                stats["errors"] += 1
                _update_feed_status(conn, feed, str(exc))
                print(f"  -> [取得エラー] {name}: {exc}", file=sys.stderr)
                continue

            new_articles = [a for a in articles if a["article_key"] not in existing_keys]
            if not new_articles:
                print(f"  -> 新着なし（取得 {len(articles)} 件）")
                continue

            # 古い記事から順に通知するため昇順ソート
            new_articles.sort(key=lambda a: a.get("published_dt") or datetime.min.replace(tzinfo=timezone.utc))

            feed_sent = 0
            for art in new_articles:
                key = art["article_key"]
                existing_keys.add(key)

                if init_mode:
                    _mark_article_seen(
                        conn, key, name, art["title"], "", art["url"],
                        art.get("image_url", ""), [], art.get("published_at", ""),
                    )
                    stats["seen_added"] += 1
                    continue

                matched, matched_kws = match_article_keywords(
                    art["title"], art.get("tags"), include_kws, exclude_kws, filter_mode
                )
                if not matched:
                    _mark_article_seen(
                        conn, key, name, art["title"], "", art["url"],
                        art.get("image_url", ""), [], art.get("published_at", ""),
                    )
                    stats["seen_added"] += 1
                    continue

                if not art.get("image_url") and art["url"].startswith(("http://", "https://")):
                    art["image_url"] = extract_og_image(art["url"])

                title_ja = translate_to_ja(art["title"])
                embed = build_discord_embed(name, color, art, title_ja, matched_kws)
                ok = send_discord_embed(embed, webhook_url)
                if ok:
                    _mark_article_seen(
                        conn, key, name, art["title"], title_ja, art["url"],
                        art.get("image_url", ""), matched_kws, art.get("published_at", ""),
                    )
                    stats["seen_added"] += 1
                    stats["notified"] += 1
                    feed_sent += 1
                    print(f"  -> [通知送信] {art['title'][:70]}")
                    time.sleep(max(0.5, delay_sec))
                else:
                    stats["errors"] += 1

            conn.commit()
            if init_mode:
                print(f"  -> 既読登録: {len(new_articles)} 件")
            else:
                print(f"  -> 完了: 新着 {len(new_articles)} 件 / 通知 {feed_sent} 件")

    print(
        f"--- {mode_label} 完了 (feeds={stats['feeds']}, seen_added={stats['seen_added']}, "
        f"notified={stats['notified']}, errors={stats['errors']}) ---"
    )
    return stats


def run_test_notification(db_file: str = LOCAL_DB_FILE) -> int:
    """有効フィードから最新記事1件を取得し、既読DBを汚さずにDiscordへテスト送信する。"""
    webhook_url = get_webhook_url()
    if not webhook_url:
        print("[エラー] DISCORD_RSS_WEBHOOK_URL（または DISCORD_WEBHOOK_URL）が未設定です", file=sys.stderr)
        return 1

    file_config = load_config()
    include_kws = file_config.get("include_keywords") or []
    exclude_kws = file_config.get("exclude_keywords") or []
    feeds = [f for f in (file_config.get("feeds") or []) if f.get("enabled", True)]

    for feed in feeds:
        try:
            articles = fetch_feed_articles(feed)
            if not articles:
                continue
            art = articles[0]
            if not art.get("image_url"):
                art["image_url"] = extract_og_image(art["url"])
            _, matched_kws = match_article_keywords(
                art["title"], art.get("tags"), include_kws, exclude_kws, "all"
            )
            title_ja = translate_to_ja(art["title"])
            embed = build_discord_embed(
                feed["name"], int(feed.get("color", 3447003)), art, title_ja, matched_kws, is_test=True
            )
            if send_discord_embed(embed, webhook_url):
                print(f"TEST_SENT_OK: [{feed['name']}] {art['title']}")
                return 0
            return 1
        except Exception as exc:
            print(f"  [スキップ] {feed.get('name')}: {exc}")
    print("[エラー] テスト送信できる記事が取得できませんでした", file=sys.stderr)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Overseas Fashion & Sneaker RSS Monitor")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--init", action="store_true", help="現在の最新記事を通知せず既読登録のみ行う")
    group.add_argument("--once", action="store_true", help="1回だけ全フィードをチェックして終了")
    group.add_argument("--test", action="store_true", help="最新記事1件をテスト通知（既読DB未変更）")
    args = parser.parse_args()

    if args.init:
        stats = run_check(init_mode=True)
        return 0 if stats["feeds"] > 0 else 1
    if args.once:
        stats = run_check(init_mode=False)
        return 0 if stats["feeds"] > 0 else 1
    if args.test:
        return run_test_notification()

    cfg = load_config()
    interval_min = max(1, int(cfg.get("check_interval_minutes", 10)))
    print(f"📰 海外RSS常駐監視を開始します（間隔: {interval_min}分 / 停止: Ctrl+C）")
    try:
        while True:
            try:
                run_check(init_mode=False)
            except Exception as exc:
                print(f"[エラー] チェック中に問題が発生しました: {exc}", file=sys.stderr)
            time.sleep(interval_min * 60)
    except KeyboardInterrupt:
        print("\nRSS監視を停止しました。")
        return 0


if __name__ == "__main__":
    sys.exit(main())
