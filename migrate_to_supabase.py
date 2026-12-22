"""
ローカル SQLite (monitor_sites.db) から Supabase PostgreSQL へ全データを冪等移行するスクリプト。

使い方:
  1. 件数確認のみ（書き込みなし）:
     python migrate_to_supabase.py --dry-run

  2. 本番移行（環境変数 DATABASE_URL または --database-url を指定）:
     set DATABASE_URL=postgresql://postgres.xxx:PASSWORD@aws-0-ap-northeast-1.pooler.supabase.com:6543/postgres
     python migrate_to_supabase.py
"""

from __future__ import annotations

import argparse
from contextlib import closing
import os
import sqlite3
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import db

SITE_COLUMNS = [
    "id",
    "site_name",
    "url",
    "selector",
    "last_value",
    "timeout_ms",
    "interval_sec",
    "last_checked",
    "fail_count",
    "mode",
    "filter_keywords",
    "priority_keywords",
    "exclude_keywords",
    "notify_restock",
    "notify_sold_out_new",
    "webhook_url",
    "priority_webhook_url",
    "etag",
    "last_modified",
    "last_repair_attempt",
]

SEEN_COLUMNS = [
    "site_id",
    "item_key",
    "title",
    "first_seen",
    "in_stock",
    "price",
    "price_currency",
    "available_variants",
    "image_url",
    "last_seen",
]


def _read_sqlite_rows(sqlite_path: str) -> tuple[list[tuple], list[tuple]]:
    if not os.path.exists(sqlite_path):
        raise FileNotFoundError(f"SQLiteファイルが見つかりません: {sqlite_path}")

    with closing(sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)) as sconn:
        scur = sconn.cursor()
        site_cols_existing = {r[1] for r in scur.execute("PRAGMA table_info(sites)")}
        seen_cols_existing = {r[1] for r in scur.execute("PRAGMA table_info(seen_items)")}

        site_select = ", ".join(
            col if col in site_cols_existing else f"NULL AS {col}"
            for col in SITE_COLUMNS
        )
        seen_select = ", ".join(
            col if col in seen_cols_existing else f"NULL AS {col}"
            for col in SEEN_COLUMNS
        )

        sites = scur.execute(f"SELECT {site_select} FROM sites ORDER BY id ASC").fetchall()
        seen_items = scur.execute(
            f"SELECT {seen_select} FROM seen_items ORDER BY site_id ASC, item_key ASC"
        ).fetchall()
    return sites, seen_items


def _normalize_site_row(row: tuple) -> tuple:
    vals = list(row)
    defaults = {
        "timeout_ms": 10000,
        "interval_sec": 600,
        "last_checked": 0.0,
        "fail_count": 0,
        "mode": "new_only",
        "filter_keywords": "",
        "priority_keywords": "",
        "exclude_keywords": "",
        "notify_restock": 1,
        "notify_sold_out_new": 0,
        "webhook_url": "",
        "priority_webhook_url": "",
        "etag": "",
        "last_modified": "",
        "last_repair_attempt": 0.0,
    }
    for idx, col in enumerate(SITE_COLUMNS):
        if vals[idx] is None and col in defaults:
            vals[idx] = defaults[col]
    return tuple(vals)


def _normalize_seen_row(row: tuple) -> tuple:
    vals = list(row)
    defaults = {
        "in_stock": -1,
        "price_currency": "",
        "available_variants": "",
        "image_url": "",
        "last_seen": "",
    }
    for idx, col in enumerate(SEEN_COLUMNS):
        if vals[idx] is None and col in defaults:
            vals[idx] = defaults[col]
    return tuple(vals)


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate monitor_sites.db to Supabase PostgreSQL")
    parser.add_argument(
        "--sqlite",
        default=db.DEFAULT_DB_FILE,
        help="移行元 SQLite DB ファイルパス",
    )
    parser.add_argument(
        "--database-url",
        default="",
        help="移行先 PostgreSQL DATABASE_URL（未指定時は環境変数 DATABASE_URL）",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="seen_items 移行時のバッチサイズ",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="移行元SQLiteの内容確認のみ行い、PostgreSQLへの書き込みは行わない",
    )
    args = parser.parse_args()

    sites_raw, seen_raw = _read_sqlite_rows(args.sqlite)
    sites = [_normalize_site_row(r) for r in sites_raw]
    seen_items = [_normalize_seen_row(r) for r in seen_raw]

    print(f"[SQLite] ファイル: {args.sqlite}")
    print(f"[SQLite] sites={len(sites)} 件 / seen_items={len(seen_items)} 件")
    if sites:
        print("[SQLite] サンプルサイト（先頭3件）:")
        for r in sites[:3]:
            print(f"  - id={r[0]} | {r[1]} | {r[3]} | {r[2]}")

    if args.dry_run:
        print("DRY_RUN_OK: PostgreSQL への書き込みはスキップしました。")
        return 0

    if args.database_url.strip():
        os.environ["DATABASE_URL"] = args.database_url.strip()

    if not db.is_postgres():
        print(
            "[エラー] DATABASE_URL が未設定です。環境変数 DATABASE_URL を設定するか --database-url を指定してください。",
            file=sys.stderr,
        )
        return 1

    pg_conn = db.connect_db()
    try:
        db.prepare_db(pg_conn)
        cur = pg_conn.cursor()

        # 1) sites 移行（idを保持しつつ冪等更新）
        placeholders = ", ".join(["%s"] * len(SITE_COLUMNS))
        col_list = ", ".join(SITE_COLUMNS)
        update_assign = ", ".join(
            f"{c} = EXCLUDED.{c}" for c in SITE_COLUMNS if c != "id"
        )
        site_upsert_sql = (
            f"INSERT INTO sites ({col_list}) VALUES ({placeholders}) "
            f"ON CONFLICT (id) DO UPDATE SET {update_assign}"
        )
        if sites:
            cur.executemany(site_upsert_sql, sites)

        # 2) seen_items 移行（バッチ単位・ON CONFLICT DO NOTHING）
        seen_placeholders = ", ".join(["%s"] * len(SEEN_COLUMNS))
        seen_col_list = ", ".join(SEEN_COLUMNS)
        seen_insert_sql = (
            f"INSERT INTO seen_items ({seen_col_list}) VALUES ({seen_placeholders}) "
            "ON CONFLICT (site_id, item_key) DO NOTHING"
        )
        batch_size = max(1, int(args.batch_size))
        for i in range(0, len(seen_items), batch_size):
            batch = seen_items[i : i + batch_size]
            cur.executemany(seen_insert_sql, batch)
            print(f"  -> seen_items 移行進捗: {min(i + len(batch), len(seen_items))}/{len(seen_items)}")

        # 3) PostgreSQL シーケンス同期（次回INSERTのid衝突防止）
        cur.execute(
            "SELECT setval(pg_get_serial_sequence('sites', 'id'), COALESCE((SELECT MAX(id) FROM sites), 1), true)"
        )
        pg_conn.commit()

        # 4) 件数比較
        pg_sites_cnt = cur.execute("SELECT COUNT(*) FROM sites").fetchone()[0]
        pg_seen_cnt = cur.execute("SELECT COUNT(*) FROM seen_items").fetchone()[0]
        print(f"[比較] sites     : SQLite={len(sites)} vs PostgreSQL={pg_sites_cnt}")
        print(f"[比較] seen_items: SQLite={len(seen_items)} vs PostgreSQL={pg_seen_cnt}")
        print("MIGRATION_DONE")
        return 0
    except Exception:
        pg_conn.rollback()
        raise
    finally:
        pg_conn.close()


if __name__ == "__main__":
    sys.exit(main())
