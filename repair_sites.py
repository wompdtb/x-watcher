r"""
監視サイトの失敗巡回・原因診断・セレクタ修復・検証・Discord通知を行うCLIツール。
常時稼働中の monitor.py とは独立して動作し、DB書き込み時のみ短いトランザクションで接続する。
"""

import argparse
from contextlib import closing
import json
import os
import sqlite3
import sys
import time

try:
    import winreg
except ImportError:
    winreg = None

from playwright.sync_api import sync_playwright

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import monitor


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _read_user_env_winreg(name: str) -> str:
    if winreg is None:
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            val, _ = winreg.QueryValueEx(key, name)
            return str(val or "").strip()
    except Exception:
        return ""


def _read_env(name: str) -> str:
    return os.environ.get(name, "").strip() or _read_user_env_winreg(name)


def _hydrate_monitor_env() -> None:
    """monitor.py の環境変数未設定項目を HKCU\\Environment から補完する。"""
    if not monitor.GEMINI_API_KEY:
        monitor.GEMINI_API_KEY = _read_env("GEMINI_API_KEY")
    raw_model = _read_env("GEMINI_MODEL")
    if raw_model:
        monitor.GEMINI_MODEL = monitor._resolve_gemini_model(raw_model)
    if not monitor.WEBHOOK_URL:
        monitor.WEBHOOK_URL = _read_env("DISCORD_WEBHOOK_URL")
    if not monitor.PRIORITY_WEBHOOK_URL:
        monitor.PRIORITY_WEBHOOK_URL = _read_env("DISCORD_PRIORITY_WEBHOOK_URL")


def _get_notify_webhook_url() -> str:
    return _read_env("DISCORD_WEBHOOK_URL") or _read_env("DISCORD_DIGEST_WEBHOOK_URL")


def _format_samples(items: dict[str, dict], limit: int = 5) -> list[str]:
    return [monitor._item_sample_label(v) for v in list(items.values())[:limit]]


def _live_fetch_items(url: str, selector: str, timeout_ms: int = 10000) -> dict:
    sel_clean = (selector or "").strip()
    timeout_sec = max(10, int(timeout_ms) // 1000)

    if sel_clean == monitor.SHOPIFY_MARKER:
        res = monitor.fetch_shopify_products(url, timeout_sec=timeout_sec)
        items = res.get("items") or {}
        if res.get("status") != "ok" or not items:
            return {
                "ok": False,
                "count": 0,
                "samples": [],
                "items": {},
                "error": res.get("error") or "Shopify JSON から商品を取得できませんでした。",
            }
        return {
            "ok": True,
            "count": len(items),
            "samples": _format_samples(items),
            "items": items,
            "error": "",
        }

    if sel_clean == monitor.ACRNM_MARKER:
        res = monitor.fetch_acrnm_product(url, timeout_sec=timeout_sec)
        items = res.get("items") or {}
        if res.get("status") != "ok" or not items:
            return {
                "ok": False,
                "count": 0,
                "samples": [],
                "items": {},
                "error": res.get("error") or "ACRONYM商品ページから取得できませんでした。",
            }
        return {
            "ok": True,
            "count": len(items),
            "samples": _format_samples(items),
            "items": items,
            "error": "",
        }

    try:
        with sync_playwright() as p:
            browser, context = monitor.launch_browser(p)
            page = context.new_page()
            try:
                items = monitor.fetch_items_playwright(page, url, sel_clean, int(timeout_ms))
                return {
                    "ok": True,
                    "count": len(items),
                    "samples": _format_samples(items),
                    "items": items,
                    "error": "",
                }
            finally:
                page.close()
                browser.close()
    except Exception as e:
        return {
            "ok": False,
            "count": 0,
            "samples": [],
            "items": {},
            "error": str(e),
        }


def _diagnose_page(
    url: str,
    selector: str,
    timeout_ms: int = 15000,
    html_limit: int = 12000,
) -> dict:
    live = _live_fetch_items(url, selector, timeout_ms=timeout_ms)
    if live["ok"] and live["count"] > 0:
        return {
            "ok": True,
            "count": live["count"],
            "samples": live["samples"],
            "http_status": 200,
            "final_url": url,
            "title": "",
            "block_reason": "",
            "live_error": "",
            "candidate_counts": {},
            "clean_html": "",
        }

    diag = {
        "ok": False,
        "count": 0,
        "samples": [],
        "http_status": None,
        "final_url": url,
        "title": "",
        "block_reason": "",
        "live_error": live.get("error") or "",
        "candidate_counts": {},
        "clean_html": "",
    }

    try:
        with sync_playwright() as p:
            browser, context = monitor.launch_browser(p)
            page = context.new_page()
            try:
                response = page.goto(url, wait_until="domcontentloaded", timeout=max(30000, int(timeout_ms)))
                page.wait_for_timeout(3000)
                diag["http_status"] = response.status if response is not None else None
                diag["final_url"] = page.url or url
                try:
                    diag["title"] = page.title() or ""
                except Exception:
                    diag["title"] = ""
                try:
                    body_text = page.evaluate(
                        "() => (document.body && document.body.innerText) ? document.body.innerText.slice(0, 4000) : ''"
                    ) or ""
                except Exception:
                    body_text = ""

                diag["block_reason"] = monitor.detect_error_or_block_page(
                    diag["title"], body_text, diag["http_status"]
                )
                try:
                    diag["candidate_counts"] = page.evaluate(
                        """() => ({
                            links: document.querySelectorAll('a[href]').length,
                            articles: document.querySelectorAll('article').length,
                            list_items: document.querySelectorAll('li').length,
                            product_like: document.querySelectorAll('[class*="product"], [class*="item"], [class*="card"]').length
                        })"""
                    )
                except Exception:
                    diag["candidate_counts"] = {}

                try:
                    clean_html = page.evaluate(monitor.CLEAN_HTML_JS) or ""
                    diag["clean_html"] = clean_html[: max(0, int(html_limit))]
                except Exception as html_e:
                    diag["clean_html"] = f"[HTML抽出失敗: {html_e}]"
            finally:
                page.close()
                browser.close()
    except Exception as e:
        diag["diag_error"] = str(e)

    return diag


def _fetch_site_row(site_id: int) -> dict | None:
    with closing(monitor.connect_db(monitor.DB_FILE)) as conn:
        monitor.prepare_db(conn)
        row = conn.execute(
            """
            SELECT s.id, s.site_name, s.url, s.selector,
                   COALESCE(s.mode, 'new_only'),
                   COALESCE(s.timeout_ms, 10000),
                   COALESCE(s.interval_sec, 600),
                   COALESCE(s.fail_count, 0),
                   COALESCE(s.last_checked, 0),
                   (SELECT COUNT(*) FROM seen_items si WHERE si.site_id = s.id) AS seen_count,
                   COALESCE(s.last_error, ''),
                   COALESCE(s.paused, 0)
            FROM sites s
            WHERE s.id = ?
            """,
            (site_id,),
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "site_name": row[1],
        "url": row[2],
        "selector": row[3],
        "mode": row[4],
        "timeout_ms": row[5],
        "interval_sec": row[6],
        "fail_count": row[7],
        "last_checked": row[8],
        "seen_count": row[9],
        "last_error": row[10],
        "paused": row[11],
    }


def _fetch_sites(
    min_fail: int = 1,
    show_all: bool = False,
    site_id: int | None = None,
    include_paused: bool = False,
) -> list[dict]:
    with closing(monitor.connect_db(monitor.DB_FILE)) as conn:
        monitor.prepare_db(conn)
        if site_id is not None:
            rows = conn.execute(
                """
                SELECT s.id, s.site_name, s.url, s.selector,
                       COALESCE(s.mode, 'new_only'),
                       COALESCE(s.timeout_ms, 10000),
                       COALESCE(s.interval_sec, 600),
                       COALESCE(s.fail_count, 0),
                       COALESCE(s.last_checked, 0),
                       (SELECT COUNT(*) FROM seen_items si WHERE si.site_id = s.id) AS seen_count,
                       COALESCE(s.last_error, ''),
                       COALESCE(s.paused, 0)
                FROM sites s
                WHERE s.id = ?
                """,
                (site_id,),
            ).fetchall()
        elif show_all:
            rows = conn.execute(
                """
                SELECT s.id, s.site_name, s.url, s.selector,
                       COALESCE(s.mode, 'new_only'),
                       COALESCE(s.timeout_ms, 10000),
                       COALESCE(s.interval_sec, 600),
                       COALESCE(s.fail_count, 0),
                       COALESCE(s.last_checked, 0),
                       (SELECT COUNT(*) FROM seen_items si WHERE si.site_id = s.id) AS seen_count,
                       COALESCE(s.last_error, ''),
                       COALESCE(s.paused, 0)
                FROM sites s
                ORDER BY s.fail_count DESC, s.id DESC
                """
            ).fetchall()
        else:
            pause_filter = "" if include_paused else "AND COALESCE(s.paused, 0) = 0"
            rows = conn.execute(
                f"""
                SELECT s.id, s.site_name, s.url, s.selector,
                       COALESCE(s.mode, 'new_only'),
                       COALESCE(s.timeout_ms, 10000),
                       COALESCE(s.interval_sec, 600),
                       COALESCE(s.fail_count, 0),
                       COALESCE(s.last_checked, 0),
                       (SELECT COUNT(*) FROM seen_items si WHERE si.site_id = s.id) AS seen_count,
                       COALESCE(s.last_error, ''),
                       COALESCE(s.paused, 0)
                FROM sites s
                WHERE COALESCE(s.fail_count, 0) >= ? {pause_filter}
                ORDER BY s.fail_count DESC, s.id DESC
                """,
                (min_fail,),
            ).fetchall()

    return [
        {
            "id": r[0],
            "site_name": r[1],
            "url": r[2],
            "selector": r[3],
            "mode": r[4],
            "timeout_ms": r[5],
            "interval_sec": r[6],
            "fail_count": r[7],
            "last_checked": r[8],
            "seen_count": r[9],
            "last_error": r[10],
            "paused": r[11],
        }
        for r in rows
    ]


def _apply_repaired_selector(
    site_id: int,
    new_url: str,
    new_selector: str,
    new_timeout_ms: int,
    items: dict[str, dict],
) -> None:
    snap_json = json.dumps(monitor.items_to_snapshot(items), ensure_ascii=False)
    with closing(monitor.connect_db(monitor.DB_FILE)) as conn:
        monitor.prepare_db(conn)
        monitor._rebaseline_seen_after_repair(conn, site_id, items)
        conn.execute(
            """
            UPDATE sites
            SET url = ?, selector = ?, timeout_ms = ?, fail_count = 0, last_repair_attempt = 0,
                last_error = '', last_value = ?, last_checked = ?, etag = '', last_modified = ''
            WHERE id = ?
            """,
            (new_url, new_selector, int(new_timeout_ms), snap_json, time.time(), site_id),
        )
        conn.commit()


def _reset_fail_count_only(site_id: int) -> None:
    with closing(monitor.connect_db(monitor.DB_FILE)) as conn:
        monitor.prepare_db(conn)
        conn.execute(
            "UPDATE sites SET fail_count = 0, last_repair_attempt = 0, last_error = '', last_checked = ? WHERE id = ?",
            (time.time(), site_id),
        )
        conn.commit()


def _record_site_error(site_id: int, error_msg: str) -> None:
    with closing(monitor.connect_db(monitor.DB_FILE)) as conn:
        monitor.prepare_db(conn)
        conn.execute(
            "UPDATE sites SET last_error = ?, last_repair_attempt = ? WHERE id = ?",
            ((error_msg or "")[:300], time.time(), site_id),
        )
        conn.commit()


def cmd_list(args: argparse.Namespace) -> int:
    sites = _fetch_sites(min_fail=args.min_fail, show_all=args.all)
    print(json.dumps({"count": len(sites), "sites": sites}, ensure_ascii=False, indent=2))
    return 0


def cmd_diagnose(args: argparse.Namespace) -> int:
    site = _fetch_site_row(args.site_id)
    if not site:
        print(json.dumps({"ok": False, "error": f"site_id={args.site_id} が見つかりません"}, ensure_ascii=False))
        return 1
    diag = _diagnose_page(
        site["url"],
        site["selector"],
        timeout_ms=max(int(site["timeout_ms"]), 15000),
        html_limit=args.html_limit,
    )
    out = {"site": site, "diagnosis": diag}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_test(args: argparse.Namespace) -> int:
    site = _fetch_site_row(args.site_id)
    if not site:
        print(json.dumps({"ok": False, "error": f"site_id={args.site_id} が見つかりません"}, ensure_ascii=False))
        return 1
    target_url = (args.url or site["url"]).strip()
    timeout_ms = args.timeout_ms if args.timeout_ms is not None else site["timeout_ms"]
    res = _live_fetch_items(target_url, args.selector, timeout_ms=timeout_ms)
    out = {
        "site_id": site["id"],
        "site_name": site["site_name"],
        "url": target_url,
        "selector": args.selector,
        "ok": res["ok"],
        "count": res["count"],
        "samples": res["samples"],
        "error": res["error"],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 1


def cmd_apply(args: argparse.Namespace) -> int:
    site = _fetch_site_row(args.site_id)
    if not site:
        print(json.dumps({"ok": False, "error": f"site_id={args.site_id} が見つかりません"}, ensure_ascii=False))
        return 1

    target_url = (args.url or site["url"]).strip()
    target_selector = args.selector.strip()
    timeout_ms = int(args.timeout_ms if args.timeout_ms is not None else site["timeout_ms"])

    live = _live_fetch_items(target_url, target_selector, timeout_ms=timeout_ms)
    items = live.get("items") or {}
    if not live["ok"] or live["count"] == 0:
        print(
            json.dumps(
                {
                    "status": "rejected",
                    "site_id": site["id"],
                    "error": live.get("error") or "実機検証で商品を取得できませんでした",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    if site["mode"] == "new_only" and live["count"] < 2 and not args.allow_single:
        print(
            json.dumps(
                {
                    "status": "rejected",
                    "site_id": site["id"],
                    "count": live["count"],
                    "error": "new_only モードでは2件以上の取得が必要です（単一許可は --allow-single を指定）",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    try:
        _apply_repaired_selector(site["id"], target_url, target_selector, timeout_ms, items)
    except sqlite3.IntegrityError as e:
        print(
            json.dumps(
                {
                    "status": "error",
                    "site_id": site["id"],
                    "error": f"DB更新時に整合性エラーが発生しました: {e}",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    print(
        json.dumps(
            {
                "status": "applied",
                "site_id": site["id"],
                "site_name": site["site_name"],
                "old_selector": site["selector"],
                "new_selector": target_selector,
                "url": target_url,
                "count": live["count"],
                "samples": live["samples"],
                "reason": args.reason or "",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


ANY_CHANGE_PRICE_CANDIDATES = (
    "#lblSellingPrice",
    '[itemprop="price"]',
    '[data-testid*="price"]',
    ".product-price",
    ".price",
)


def _send_auto_repair_summary_discord(results: list[dict], notify_all: bool = False) -> bool:
    webhook_url = _get_notify_webhook_url()
    if not webhook_url or not results:
        return False

    recovered = [r for r in results if r.get("status") == "recovered"]
    repaired = [r for r in results if r.get("status") == "repaired"]
    unresolved = [r for r in results if r.get("status") == "needs_manual_diagnosis"]

    if not notify_all and not recovered and not repaired:
        return False

    lines: list[str] = []
    for r in repaired:
        lines.append(
            f"🔧 **自動修復**: {r['site_name']} (`{r['old_selector']}` ➡️ `{r.get('new_selector', '')}` / {r.get('count', 0)}件)"
        )
    for r in recovered:
        lines.append(f"✅ **自然復旧**: {r['site_name']} ({r.get('count', 0)}件)")
    for r in unresolved:
        reason = r.get("short_reason") or r.get("initial_error") or "原因不明"
        lines.append(f"⚠️ **未復旧**: {r['site_name']}（{reason[:80]}）")

    color = 0x10B981 if (repaired or recovered) and not unresolved else (0xF59E0B if (repaired or recovered) else 0xEF4444)
    embed = {
        "title": "🔧 監視サイト クラウド自動修復レポート",
        "description": "\n".join(lines)[:3800],
        "color": color,
    }
    return bool(monitor.post_discord_webhook({"embeds": [embed]}, webhook_url=webhook_url))


def cmd_auto_repair(args: argparse.Namespace) -> int:
    targets = _fetch_sites(min_fail=args.min_fail, site_id=args.site_id, include_paused=bool(args.site_id))
    results: list[dict] = []

    for site in targets:
        site_id = site["id"]
        name = site["site_name"]
        url = site["url"]
        selector = site["selector"]
        timeout_ms = max(int(site["timeout_ms"]), 15000)

        # 1) 現行セレクタで再テスト
        live = _live_fetch_items(url, selector, timeout_ms=timeout_ms)
        if live["ok"] and live["count"] > 0:
            if not args.dry_run:
                _reset_fail_count_only(site_id)
            results.append(
                {
                    "site_id": site_id,
                    "site_name": name,
                    "url": url,
                    "old_selector": selector,
                    "status": "recovered",
                    "count": live["count"],
                    "samples": live["samples"],
                    "dry_run": args.dry_run,
                }
            )
            continue

        initial_err = live.get("error") or ""
        is_blocked = monitor.is_bot_block_error(initial_err)

        # 2) 詳細診断（リダイレクト先・Botブロック確認）
        diag = _diagnose_page(url, selector, timeout_ms=timeout_ms, html_limit=12000)
        final_url = (diag.get("final_url") or url).strip()
        block_reason = (diag.get("block_reason") or "").strip()
        if block_reason or monitor.is_bot_block_error(block_reason):
            is_blocked = True

        # 2a) 恒久リダイレクト（HTTP 200 かつ Botブロックなし）で新URLで取れる場合は自動追従
        if not is_blocked and final_url and final_url != url and diag.get("http_status") == 200:
            redir_live = _live_fetch_items(final_url, selector, timeout_ms=timeout_ms)
            if redir_live["ok"] and redir_live["count"] > 0:
                if not args.dry_run:
                    _apply_repaired_selector(site_id, final_url, selector, int(site["timeout_ms"]), redir_live["items"])
                results.append(
                    {
                        "site_id": site_id,
                        "site_name": name,
                        "url": final_url,
                        "old_selector": selector,
                        "new_selector": selector,
                        "status": "repaired",
                        "count": redir_live["count"],
                        "samples": redir_live["samples"],
                        "reason": f"リダイレクト先URLへ自動更新: {final_url}",
                        "dry_run": args.dry_run,
                    }
                )
                continue

        # 3) Botブロックされていない場合のみ自動修復を試行
        gemini_error = ""
        if is_blocked:
            gemini_error = f"Bot対策のため自動修復スキップ: {block_reason or initial_err}"
        elif site["mode"] == "any_change":
            repaired_single = False
            for cand in ANY_CHANGE_PRICE_CANDIDATES:
                if cand == selector:
                    continue
                cand_live = _live_fetch_items(final_url or url, cand, timeout_ms=timeout_ms)
                if cand_live["ok"] and cand_live["count"] > 0:
                    if not args.dry_run:
                        _apply_repaired_selector(
                            site_id, final_url or url, cand, int(site["timeout_ms"]), cand_live["items"]
                        )
                    results.append(
                        {
                            "site_id": site_id,
                            "site_name": name,
                            "url": final_url or url,
                            "old_selector": selector,
                            "new_selector": cand,
                            "status": "repaired",
                            "count": cand_live["count"],
                            "samples": cand_live["samples"],
                            "reason": f"any_change 価格セレクタ自動検出: {cand}",
                            "dry_run": args.dry_run,
                        }
                    )
                    repaired_single = True
                    break
            if repaired_single:
                continue
        elif site["mode"] == "new_only" and monitor.GEMINI_API_KEY and monitor.genai is not None:
            target_url = final_url if (final_url and diag.get("http_status") == 200) else url
            try:
                rep = monitor.detect_selector_with_gemini(target_url, timeout_ms=timeout_ms)
            except Exception as e:
                rep = {"ok": False, "error": str(e)}

            if rep.get("ok") and rep.get("items"):
                new_sel = rep["selector"]
                rep_items = rep["items"]
                if not args.dry_run:
                    _apply_repaired_selector(site_id, target_url, new_sel, int(site["timeout_ms"]), rep_items)
                results.append(
                    {
                        "site_id": site_id,
                        "site_name": name,
                        "url": target_url,
                        "old_selector": selector,
                        "new_selector": new_sel,
                        "status": "repaired",
                        "count": rep.get("count", len(rep_items)),
                        "samples": rep.get("samples", []),
                        "reason": rep.get("reason", ""),
                        "dry_run": args.dry_run,
                    }
                )
                continue
            gemini_error = rep.get("error") or ""
        elif site["mode"] == "new_only":
            gemini_error = "GEMINI_API_KEY または google-genai が利用不可"

        # 4) 未復旧: 診断結果をDBの last_error に記録
        if block_reason:
            short_reason = f"Bot対策: {block_reason}"
        elif "timeout" in initial_err.lower() or "timed out" in initial_err.lower():
            short_reason = "接続タイムアウト"
        else:
            short_reason = (gemini_error or initial_err or "取得失敗")[:200]

        if not args.dry_run:
            _record_site_error(site_id, short_reason)

        results.append(
            {
                "site_id": site_id,
                "site_name": name,
                "url": url,
                "old_selector": selector,
                "mode": site["mode"],
                "fail_count": site["fail_count"],
                "status": "needs_manual_diagnosis",
                "short_reason": short_reason,
                "initial_error": initial_err,
                "gemini_error": gemini_error,
                "diagnosis": diag,
            }
        )

    discord_sent = False
    if args.notify_discord and not args.dry_run:
        discord_sent = _send_auto_repair_summary_discord(results, notify_all=args.notify_all)

    print(
        json.dumps(
            {
                "checked": len(targets),
                "dry_run": args.dry_run,
                "discord_sent": discord_sent,
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _sanitize_embeds(raw_embeds: list) -> list[dict]:
    clean: list[dict] = []
    if not isinstance(raw_embeds, list):
        return clean
    for emb in raw_embeds:
        if not isinstance(emb, dict):
            continue
        desc = str(emb.get("description") or "").strip()
        if not desc:
            continue
        title = str(emb.get("title") or "監視サイト修復レポート")[:256]
        try:
            color = int(emb.get("color", 0x10B981))
        except (TypeError, ValueError):
            color = 0x10B981
        item: dict = {
            "title": title,
            "description": desc[:4000],
            "color": color,
        }
        url = str(emb.get("url") or "").strip()
        if url.startswith(("http://", "https://")):
            item["url"] = url
        clean.append(item)
    return clean


def cmd_notify(args: argparse.Namespace) -> int:
    if not os.path.exists(args.report_json):
        print(f"[エラー] JSONファイルが見つかりません: {args.report_json}", file=sys.stderr)
        return 1

    with open(args.report_json, "r", encoding="utf-8") as f:
        data = json.load(f)

    content = str(data.get("content") or "").strip()
    embeds = _sanitize_embeds(data.get("embeds") or [])
    if not content and not embeds:
        print("[エラー] 送信する content または有効な embeds がありません", file=sys.stderr)
        return 1

    if args.dry_run:
        print(f"DRY_RUN_OK: content_len={len(content)}, embeds={len(embeds)}")
        return 0

    webhook_url = _get_notify_webhook_url()
    if not webhook_url:
        print(
            "[エラー] 環境変数 DISCORD_WEBHOOK_URL および DISCORD_DIGEST_WEBHOOK_URL が未設定です",
            file=sys.stderr,
        )
        return 1

    if not embeds:
        if not monitor.post_discord_webhook({"content": content[:1900]}, webhook_url=webhook_url):
            print("[エラー] Discordへの送信に失敗しました", file=sys.stderr)
            return 1
        print("DISCORD_REPAIR_REPORT_SENT")
        return 0

    batches: list[list[dict]] = []
    current_batch: list[dict] = []
    current_chars = len(content or "")
    for emb in embeds:
        emb_chars = monitor._embed_char_count(emb)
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
        if not monitor.post_discord_webhook(payload, webhook_url=webhook_url):
            print(f"[エラー] Discordへの送信に失敗しました (batch {idx + 1}/{len(batches)})", file=sys.stderr)
            return 1

    print("DISCORD_REPAIR_REPORT_SENT")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="監視サイト失敗巡回・修復CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="失敗サイト（または全サイト）一覧をJSON出力")
    p_list.add_argument("--all", action="store_true", help="正常サイトを含めて全件出力")
    p_list.add_argument("--min-fail", type=int, default=1, help="抽出する最小 fail_count（既定: 1）")
    p_list.set_defaults(func=cmd_list)

    p_diag = sub.add_parser("diagnose", help="指定サイトの実ページ診断をJSON出力")
    p_diag.add_argument("site_id", type=int, help="対象 site_id")
    p_diag.add_argument("--html-limit", type=int, default=12000, help="clean_html の最大文字数")
    p_diag.set_defaults(func=cmd_diagnose)

    p_test = sub.add_parser("test", help="指定セレクタを実機テスト（DB未変更）")
    p_test.add_argument("site_id", type=int, help="対象 site_id")
    p_test.add_argument("--selector", required=True, help="テストするセレクタまたはマーカー")
    p_test.add_argument("--url", default="", help="差し替えURL（省略時はDB値）")
    p_test.add_argument("--timeout-ms", type=int, default=None, help="タイムアウト(ms)")
    p_test.set_defaults(func=cmd_test)

    p_apply = sub.add_parser("apply", help="実機検証に合格したセレクタのみDBへ適用")
    p_apply.add_argument("site_id", type=int, help="対象 site_id")
    p_apply.add_argument("--selector", required=True, help="適用するセレクタまたはマーカー")
    p_apply.add_argument("--url", default="", help="差し替えURL（省略時はDB値）")
    p_apply.add_argument("--timeout-ms", type=int, default=None, help="タイムアウト(ms)")
    p_apply.add_argument("--reason", default="", help="修復理由メモ")
    p_apply.add_argument("--allow-single", action="store_true", help="new_onlyでも1件取得を許可")
    p_apply.set_defaults(func=cmd_apply)

    p_auto = sub.add_parser("auto-repair", help="失敗サイトを自動再テスト・Gemini修復・診断")
    p_auto.add_argument("--site-id", type=int, default=None, help="特定 site_id のみ対象")
    p_auto.add_argument("--min-fail", type=int, default=1, help="対象とする最小 fail_count（既定: 1）")
    p_auto.add_argument("--dry-run", action="store_true", help="DBを更新せず検証・診断のみ行う")
    p_auto.add_argument("--notify-discord", action="store_true", help="修復/復旧結果をDiscordへ通知")
    p_auto.add_argument("--notify-all", action="store_true", help="未復旧のみでもDiscord通知を送信")
    p_auto.set_defaults(func=cmd_auto_repair)

    p_notify = sub.add_parser("notify", help="修復レポートJSONをDiscord Webhookへ送信")
    p_notify.add_argument("--report-json", required=True, help="送信するレポートJSONパス")
    p_notify.add_argument("--dry-run", action="store_true", help="送信せずペイロード検証のみ行う")
    p_notify.set_defaults(func=cmd_notify)

    return parser


def main() -> int:
    _configure_stdio()
    _hydrate_monitor_env()
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
