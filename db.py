"""
SQLite / Supabase PostgreSQL デュアル対応DB抽象化層。

- 環境変数 `DATABASE_URL` が設定されている場合: PostgreSQL (psycopg v3) に接続
  ※ Supabase PgBouncer Transaction Pooler (ポート6543) 対応のため prepare_threshold=None を強制
- 未設定の場合: ローカル SQLite (`monitor_sites.db`) に接続
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from typing import Any, Iterable, Sequence
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

try:
    import psycopg
except ImportError:
    psycopg = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB_FILE = os.path.join(BASE_DIR, "monitor_sites.db")

DBIntegrityError: tuple[type[BaseException], ...]
if psycopg is not None:
    DBIntegrityError = (sqlite3.IntegrityError, psycopg.IntegrityError)
else:
    DBIntegrityError = (sqlite3.IntegrityError,)

_INSERT_OR_IGNORE_RE = re.compile(
    r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\b",
    re.IGNORECASE,
)


def get_database_url() -> str:
    raw = (os.environ.get("DATABASE_URL") or "").strip()
    if not raw:
        return ""
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://"):]
    return raw


def is_postgres() -> bool:
    return bool(get_database_url())


def _ensure_sslmode(dsn: str) -> str:
    parsed = urlparse(dsn)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    host = (parsed.hostname or "").lower()
    if "sslmode" not in params and host not in ("localhost", "127.0.0.1", "::1"):
        params["sslmode"] = "require"
        return urlunparse(parsed._replace(query=urlencode(params)))
    return dsn


def _replace_qmarks_outside_quotes(sql: str) -> str:
    out: list[str] = []
    in_single = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_single and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single = not in_single
        elif ch == "?" and not in_single:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def translate_sql_for_postgres(sql: str) -> str:
    """SQLite互換SQLをPostgreSQL (psycopg v3) 用SQLへ安全に変換する。"""
    converted = _replace_qmarks_outside_quotes(sql)
    if _INSERT_OR_IGNORE_RE.match(converted):
        converted = _INSERT_OR_IGNORE_RE.sub("INSERT INTO", converted, count=1)
        stripped = converted.rstrip()
        trailing_semi = ";" if stripped.endswith(";") else ""
        if trailing_semi:
            stripped = stripped[:-1].rstrip()
        if "ON CONFLICT" not in stripped.upper():
            converted = f"{stripped} ON CONFLICT DO NOTHING{trailing_semi}"
    return converted


class DBCursor:
    def __init__(self, raw_cursor: Any, use_postgres: bool) -> None:
        self._cur = raw_cursor
        self._pg = use_postgres
        self._lastrowid: int | None = None

    def _prepare(self, sql: str) -> str:
        return translate_sql_for_postgres(sql) if self._pg else sql

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> "DBCursor":
        query = self._prepare(sql)
        if params is None:
            self._cur.execute(query)
        else:
            self._cur.execute(query, params)
        if not self._pg:
            self._lastrowid = getattr(self._cur, "lastrowid", None)
        return self

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> "DBCursor":
        rows = list(seq_of_params)
        if not rows:
            return self
        query = self._prepare(sql)
        self._cur.executemany(query, rows)
        return self

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()

    @property
    def rowcount(self) -> int:
        return int(getattr(self._cur, "rowcount", -1))

    @property
    def lastrowid(self) -> int | None:
        if not self._pg:
            return getattr(self._cur, "lastrowid", self._lastrowid)
        return self._lastrowid

    def __iter__(self):
        return iter(self._cur)

    def close(self) -> None:
        self._cur.close()


class DBConnection:
    def __init__(self, raw_conn: Any, use_postgres: bool) -> None:
        self._conn = raw_conn
        self.is_postgres = use_postgres

    def cursor(self) -> DBCursor:
        return DBCursor(self._conn.cursor(), self.is_postgres)

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> DBCursor:
        cur = self.cursor()
        return cur.execute(sql, params)

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> DBCursor:
        cur = self.cursor()
        return cur.executemany(sql, seq_of_params)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "DBConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            try:
                self._conn.rollback()
            except Exception:
                pass
        return False


def connect_db(db_file: str = DEFAULT_DB_FILE) -> DBConnection:
    """DATABASE_URL があれば Supabase PostgreSQL、無ければ SQLite へ接続する。"""
    dsn = get_database_url()
    if dsn:
        if psycopg is None:
            raise RuntimeError(
                "DATABASE_URL が設定されていますが psycopg が未インストールです。"
                ' `pip install "psycopg[binary]"` を実行してください。'
            )
        normalized_dsn = _ensure_sslmode(dsn)
        raw_conn = psycopg.connect(
            normalized_dsn,
            prepare_threshold=None,
            connect_timeout=15,
        )
        return DBConnection(raw_conn, use_postgres=True)

    raw_conn = sqlite3.connect(db_file, timeout=30.0)
    raw_conn.execute("PRAGMA journal_mode=WAL")
    raw_conn.execute("PRAGMA busy_timeout=30000")
    raw_conn.execute("PRAGMA synchronous=NORMAL")
    return DBConnection(raw_conn, use_postgres=False)


def _get_table_columns(cur: DBCursor, table_name: str, use_postgres: bool) -> set[str]:
    if use_postgres:
        rows = cur.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = ?
            """,
            (table_name,),
        ).fetchall()
        return {row[0] for row in rows}
    return {row[1] for row in cur.execute(f"PRAGMA table_info({table_name})")}


def prepare_db(conn: DBConnection) -> bool:
    """sites / seen_items / web_jobs テーブルと不足カラムを自動作成・マイグレーションする。"""
    cur = conn.cursor()
    pg = conn.is_postgres

    if pg:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS sites (
                id BIGSERIAL PRIMARY KEY,
                site_name TEXT,
                url TEXT UNIQUE,
                selector TEXT,
                last_value TEXT,
                timeout_ms INTEGER DEFAULT 10000,
                interval_sec INTEGER DEFAULT 600,
                last_checked DOUBLE PRECISION DEFAULT 0,
                fail_count INTEGER DEFAULT 0,
                mode TEXT DEFAULT 'new_only',
                filter_keywords TEXT DEFAULT '',
                priority_keywords TEXT DEFAULT '',
                exclude_keywords TEXT DEFAULT '',
                notify_restock INTEGER DEFAULT 1,
                notify_sold_out_new INTEGER DEFAULT 0,
                webhook_url TEXT DEFAULT '',
                priority_webhook_url TEXT DEFAULT '',
                etag TEXT DEFAULT '',
                last_modified TEXT DEFAULT '',
                last_repair_attempt DOUBLE PRECISION DEFAULT 0,
                last_error TEXT DEFAULT '',
                paused INTEGER DEFAULT 0
            )
            """
        )
        float_type = "DOUBLE PRECISION"
    else:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS sites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                site_name TEXT,
                url TEXT UNIQUE,
                selector TEXT,
                last_value TEXT,
                timeout_ms INTEGER DEFAULT 10000,
                interval_sec INTEGER DEFAULT 600,
                last_checked REAL DEFAULT 0,
                fail_count INTEGER DEFAULT 0,
                mode TEXT DEFAULT 'new_only',
                filter_keywords TEXT DEFAULT '',
                priority_keywords TEXT DEFAULT '',
                exclude_keywords TEXT DEFAULT '',
                notify_restock INTEGER DEFAULT 1,
                notify_sold_out_new INTEGER DEFAULT 0,
                webhook_url TEXT DEFAULT '',
                priority_webhook_url TEXT DEFAULT '',
                etag TEXT DEFAULT '',
                last_modified TEXT DEFAULT '',
                last_repair_attempt REAL DEFAULT 0,
                last_error TEXT DEFAULT '',
                paused INTEGER DEFAULT 0
            )
            """
        )
        float_type = "REAL"

    site_cols = _get_table_columns(cur, "sites", pg)
    site_migrations = {
        "timeout_ms": "INTEGER DEFAULT 10000",
        "interval_sec": "INTEGER DEFAULT 600",
        "last_checked": f"{float_type} DEFAULT 0",
        "fail_count": "INTEGER DEFAULT 0",
        "mode": "TEXT DEFAULT 'new_only'",
        "filter_keywords": "TEXT DEFAULT ''",
        "priority_keywords": "TEXT DEFAULT ''",
        "exclude_keywords": "TEXT DEFAULT ''",
        "notify_restock": "INTEGER DEFAULT 1",
        "notify_sold_out_new": "INTEGER DEFAULT 0",
        "webhook_url": "TEXT DEFAULT ''",
        "priority_webhook_url": "TEXT DEFAULT ''",
        "etag": "TEXT DEFAULT ''",
        "last_modified": "TEXT DEFAULT ''",
        "last_repair_attempt": f"{float_type} DEFAULT 0",
        "last_error": "TEXT DEFAULT ''",
        "paused": "INTEGER DEFAULT 0",
    }
    for col, definition in site_migrations.items():
        if col not in site_cols:
            cur.execute(f"ALTER TABLE sites ADD COLUMN {col} {definition}")

    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS seen_items (
            site_id INTEGER NOT NULL,
            item_key TEXT NOT NULL,
            title TEXT,
            first_seen TEXT,
            in_stock INTEGER DEFAULT -1,
            price {float_type},
            price_currency TEXT DEFAULT '',
            available_variants TEXT DEFAULT '',
            image_url TEXT DEFAULT '',
            last_seen TEXT DEFAULT '',
            PRIMARY KEY (site_id, item_key)
        )
        """
    )
    seen_cols = _get_table_columns(cur, "seen_items", pg)
    seen_migrations = {
        "in_stock": "INTEGER DEFAULT -1",
        "price": float_type,
        "price_currency": "TEXT DEFAULT ''",
        "available_variants": "TEXT DEFAULT ''",
        "image_url": "TEXT DEFAULT ''",
        "last_seen": "TEXT DEFAULT ''",
    }
    for col, definition in seen_migrations.items():
        if col not in seen_cols:
            cur.execute(f"ALTER TABLE seen_items ADD COLUMN {col} {definition}")

    id_def = "BIGSERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS web_jobs (
            id {id_def},
            job_type TEXT NOT NULL,
            url TEXT NOT NULL,
            selector TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'queued',
            result_json TEXT DEFAULT '',
            created_at {float_type} DEFAULT 0,
            updated_at {float_type} DEFAULT 0
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_seen_items_site_id ON seen_items (site_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_web_jobs_status_created ON web_jobs (status, created_at)")

    # --- 海外ファッション・スニーカー RSS ニュース監視用テーブル ---
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS rss_feeds (
            id {id_def},
            name TEXT NOT NULL,
            url TEXT UNIQUE NOT NULL,
            source_type TEXT DEFAULT 'rss',
            enabled INTEGER DEFAULT 1,
            filter_mode TEXT DEFAULT 'keyword',
            color INTEGER DEFAULT 3447003,
            last_checked {float_type} DEFAULT 0,
            last_error TEXT DEFAULT ''
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS rss_settings (
            key TEXT PRIMARY KEY,
            value TEXT DEFAULT ''
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS rss_seen_articles (
            article_key TEXT PRIMARY KEY,
            feed_name TEXT DEFAULT '',
            title TEXT DEFAULT '',
            title_ja TEXT DEFAULT '',
            url TEXT DEFAULT '',
            image_url TEXT DEFAULT '',
            matched_keywords TEXT DEFAULT '',
            published_at TEXT DEFAULT '',
            seen_at TEXT DEFAULT ''
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_rss_seen_seen_at ON rss_seen_articles (seen_at)")

    conn.commit()
    return True


def create_web_job(conn: DBConnection, job_type: str, url: str, selector: str = "") -> int:
    now_ts = time.time()
    cur = conn.cursor()
    if conn.is_postgres:
        row = cur.execute(
            """
            INSERT INTO web_jobs (job_type, url, selector, status, result_json, created_at, updated_at)
            VALUES (?, ?, ?, 'queued', '', ?, ?)
            RETURNING id
            """,
            (job_type, url, selector, now_ts, now_ts),
        ).fetchone()
        conn.commit()
        return int(row[0])

    cur.execute(
        """
        INSERT INTO web_jobs (job_type, url, selector, status, result_json, created_at, updated_at)
        VALUES (?, ?, ?, 'queued', '', ?, ?)
        """,
        (job_type, url, selector, now_ts, now_ts),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def get_web_job(conn: DBConnection, job_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT id, job_type, url, COALESCE(selector, ''), status,
               COALESCE(result_json, ''), COALESCE(created_at, 0), COALESCE(updated_at, 0)
        FROM web_jobs
        WHERE id = ?
        """,
        (job_id,),
    ).fetchone()
    if not row:
        return None
    parsed_result = None
    if row[5]:
        try:
            parsed_result = json.loads(row[5])
        except (TypeError, ValueError):
            parsed_result = {"ok": False, "error": row[5]}
    return {
        "id": int(row[0]),
        "job_type": row[1],
        "url": row[2],
        "selector": row[3],
        "status": row[4],
        "result": parsed_result,
        "created_at": float(row[6] or 0),
        "updated_at": float(row[7] or 0),
    }


def update_web_job(
    conn: DBConnection,
    job_id: int,
    status: str,
    result: dict[str, Any] | None = None,
) -> None:
    now_ts = time.time()
    result_json = json.dumps(result, ensure_ascii=False) if result is not None else ""
    conn.execute(
        """
        UPDATE web_jobs
        SET status = ?, result_json = ?, updated_at = ?
        WHERE id = ?
        """,
        (status, result_json, now_ts, job_id),
    )
    conn.commit()


# ---------------------------------------------------------------- RSS ニュース監視用ヘルパー
def get_rss_setting(conn: DBConnection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM rss_settings WHERE key = ?", (key,)).fetchone()
    if not row or row[0] is None or row[0] == "":
        return default
    try:
        return json.loads(row[0])
    except (TypeError, ValueError):
        return row[0]


def set_rss_setting(conn: DBConnection, key: str, value: Any) -> None:
    encoded = json.dumps(value, ensure_ascii=False)
    cur = conn.cursor()
    if conn.is_postgres:
        cur.execute(
            """
            INSERT INTO rss_settings (key, value)
            VALUES (?, ?)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """,
            (key, encoded),
        )
    else:
        cur.execute(
            """
            INSERT INTO rss_settings (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, encoded),
        )
    conn.commit()


def seed_rss_from_config(conn: DBConnection, config: dict[str, Any]) -> bool:
    """rss_feeds が空の場合のみ config.json の初期設定を DB へ投入する。"""
    seeded = False
    feed_cnt = conn.execute("SELECT COUNT(*) FROM rss_feeds").fetchone()[0]
    if int(feed_cnt or 0) == 0:
        for feed in config.get("feeds") or []:
            url = (feed.get("url") or "").strip()
            name = (feed.get("name") or "").strip()
            if not url or not name:
                continue
            conn.execute(
                """
                INSERT OR IGNORE INTO rss_feeds
                (name, url, source_type, enabled, filter_mode, color, last_checked, last_error)
                VALUES (?, ?, ?, ?, ?, ?, 0, '')
                """,
                (
                    name,
                    url,
                    (feed.get("source_type") or "rss").strip(),
                    1 if feed.get("enabled", True) else 0,
                    (feed.get("filter_mode") or "keyword").strip(),
                    int(feed.get("color", 3447003)),
                ),
            )
        conn.commit()
        seeded = True

    settings_cnt = conn.execute("SELECT COUNT(*) FROM rss_settings").fetchone()[0]
    if int(settings_cnt or 0) == 0:
        set_rss_setting(conn, "include_keywords", config.get("include_keywords") or [])
        set_rss_setting(conn, "exclude_keywords", config.get("exclude_keywords") or [])
        set_rss_setting(
            conn,
            "check_interval_minutes",
            int(config.get("check_interval_minutes", 10)),
        )
        set_rss_setting(
            conn,
            "discord_delay_sec",
            float(config.get("discord_delay_sec", 1.5)),
        )
        seeded = True
    return seeded
