r"""
せどり最新情報ダイジェストを Discord Webhook へ送信するヘルパースクリプト。

使い方:
  python C:\x_watcher\send_digest_discord.py [JSONパス] [--dry-run]
"""

import argparse
import json
import os
import sys

try:
    import winreg
except ImportError:
    winreg = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import monitor

DEFAULT_JSON_PATH = os.path.join(BASE_DIR, "latest_digest.json")


def sanitize_embeds(raw_embeds: list) -> list[dict]:
    clean: list[dict] = []
    if not isinstance(raw_embeds, list):
        return clean
    for emb in raw_embeds:
        if not isinstance(emb, dict):
            continue
        desc = str(emb.get("description") or "").strip()
        if not desc:
            continue
        title = str(emb.get("title") or "せどり情報")[:256]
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


def _read_user_env_winreg(name: str) -> str:
    if winreg is None:
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            val, _ = winreg.QueryValueEx(key, name)
            return str(val or "").strip()
    except Exception:
        return ""


def get_digest_webhook_url() -> str:
    return (
        os.environ.get("DISCORD_DIGEST_WEBHOOK_URL", "").strip()
        or _read_user_env_winreg("DISCORD_DIGEST_WEBHOOK_URL")
        or os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Send sedori digest JSON to Discord")
    parser.add_argument(
        "json_path",
        nargs="?",
        default=DEFAULT_JSON_PATH,
        help="送信するダイジェストJSONファイルのパス",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="実際の送信を行わずJSONとEmbed構成の検証のみ行う",
    )
    args = parser.parse_args()

    if not os.path.exists(args.json_path):
        print(f"[エラー] JSONファイルが見つかりません: {args.json_path}", file=sys.stderr)
        return 1

    with open(args.json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    content = str(data.get("content") or "").strip()
    embeds = sanitize_embeds(data.get("embeds") or [])

    if not content and not embeds:
        print("[エラー] 送信する content または有効な embeds がありません", file=sys.stderr)
        return 1

    if args.dry_run:
        print(f"DRY_RUN_OK: content_len={len(content)}, embeds={len(embeds)}")
        return 0

    webhook_url = get_digest_webhook_url()
    if not webhook_url:
        print(
            "[エラー] 環境変数 DISCORD_DIGEST_WEBHOOK_URL および DISCORD_WEBHOOK_URL が未設定です",
            file=sys.stderr,
        )
        return 1

    if not embeds:
        ok = monitor.post_discord_webhook({"content": content[:1900]}, webhook_url=webhook_url)
        if not ok:
            print("[エラー] Discordへの送信に失敗しました", file=sys.stderr)
            return 1
        print("DISCORD_DIGEST_SENT")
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

    print("DISCORD_DIGEST_SENT")
    return 0


if __name__ == "__main__":
    sys.exit(main())
