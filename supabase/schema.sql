-- Supabase PostgreSQL スキーマ定義（x_watcher クラウド移行用）
-- Supabase ダッシュボード → SQL Editor にそのまま貼り付けて Run してください。

CREATE TABLE IF NOT EXISTS public.sites (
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
    last_repair_attempt DOUBLE PRECISION DEFAULT 0
);

CREATE TABLE IF NOT EXISTS public.seen_items (
    site_id INTEGER NOT NULL,
    item_key TEXT NOT NULL,
    title TEXT,
    first_seen TEXT,
    in_stock INTEGER DEFAULT -1,
    price DOUBLE PRECISION,
    available_variants TEXT DEFAULT '',
    image_url TEXT DEFAULT '',
    last_seen TEXT DEFAULT '',
    PRIMARY KEY (site_id, item_key)
);

CREATE TABLE IF NOT EXISTS public.web_jobs (
    id BIGSERIAL PRIMARY KEY,
    job_type TEXT NOT NULL,
    url TEXT NOT NULL,
    selector TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    result_json TEXT DEFAULT '',
    created_at DOUBLE PRECISION DEFAULT 0,
    updated_at DOUBLE PRECISION DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_seen_items_site_id
    ON public.seen_items (site_id);

CREATE INDEX IF NOT EXISTS idx_web_jobs_status_created
    ON public.web_jobs (status, created_at);

-- セキュリティ対策（Supabase Data API からの匿名アクセスをブロック）
-- ※ 本ツールは DATABASE_URL (postgresロール / サーバーサイド) 経由でのみ接続するため
--    RLS を有効化して公開 API キーからの読み書きを遮断します。
ALTER TABLE public.sites ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.seen_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.web_jobs ENABLE ROW LEVEL SECURITY;
