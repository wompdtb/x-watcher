"""
Vercel Serverless Function 用 監視サイト管理 Web アプリ（Flask）。
- SQLite（ローカル） / Supabase PostgreSQL（DATABASE_URL設定時）両対応
- ADMIN_PASSWORD による HMAC-SHA256 署名付き HttpOnly Cookie 認証（Vercel上で未設定時は503フェイルクローズ）
- Shopify / ACRONYM は Vercel 上で即時判定・テスト
- Playwright 必須サイトは Supabase web_jobs + GitHub Actions workflow_dispatch で非同期実行＆自動ポーリング
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import os
import sys
import time

from flask import Flask, jsonify, make_response, redirect, render_template_string, request, url_for
import requests

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import db
import monitor

class _VercelPathFixMiddleware:
    """Vercel rewrite 経由で PATH_INFO が /api/index.py になった場合に本来のパスへ復元する。"""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO") or "/"
        if path in ("/api/index.py", "/api/index"):
            original = (
                environ.get("HTTP_X_FORWARDED_URI")
                or environ.get("HTTP_X_MATCHED_PATH")
                or ""
            )
            original_path = original.split("?", 1)[0].strip() if original else ""
            if not original_path or original_path in ("/api/index.py", "/api/index"):
                environ["PATH_INFO"] = "/"
            else:
                environ["PATH_INFO"] = original_path if original_path.startswith("/") else f"/{original_path}"
        return self.wsgi_app(environ, start_response)


app = Flask(__name__)
app.wsgi_app = _VercelPathFixMiddleware(app.wsgi_app)
JST = timezone(timedelta(hours=9))
SESSION_COOKIE_NAME = "xw_session"
SESSION_MAX_AGE_SEC = 14 * 24 * 60 * 60  # 14日間


def _is_api_route(path: str) -> bool:
    return (
        path in (
            "/api/health",
            "/api/run_now",
            "/api/auto_repair",
            "/api/detect_selector",
            "/api/test_selector",
            "/api/rss/run_now",
            "/api/rss/test_notify",
        )
        or path.startswith("/api/job/")
    )


def _is_vercel() -> bool:
    return os.environ.get("VERCEL") == "1"


def _get_admin_password() -> str:
    return (os.environ.get("ADMIN_PASSWORD") or "").strip()


def _get_session_secret() -> bytes:
    secret = (os.environ.get("SESSION_SECRET") or _get_admin_password()).strip()
    return hashlib.sha256(f"x_watcher_session:{secret}".encode("utf-8")).digest()


def _sign_session_token(exp_ts: int) -> str:
    payload = str(int(exp_ts))
    sig = hmac.new(_get_session_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_session_token(token: str) -> bool:
    if not token or "." not in token:
        return False
    parts = token.split(".", 1)
    if len(parts) != 2:
        return False
    payload, given_sig = parts
    try:
        exp_ts = int(payload)
    except ValueError:
        return False
    if exp_ts < int(time.time()):
        return False
    expected_sig = hmac.new(
        _get_session_secret(), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(given_sig, expected_sig)


def _is_authenticated() -> bool:
    if not _get_admin_password():
        return not _is_vercel()
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    return _verify_session_token(token)


def _github_config() -> tuple[str, str, str]:
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    repo = (os.environ.get("GITHUB_REPO") or "").strip()
    ref = (os.environ.get("GITHUB_BRANCH") or "main").strip()
    return token, repo, ref


def _has_github_actions() -> bool:
    token, repo, _ = _github_config()
    return bool(token and repo and "/" in repo)


def _dispatch_github_workflow(workflow_file: str, inputs: dict | None = None) -> tuple[bool, str]:
    token, repo, ref = _github_config()
    if not token or not repo:
        return False, "GITHUB_TOKEN または GITHUB_REPO が未設定です"
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow_file}/dispatches"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    payload: dict = {"ref": ref}
    if inputs:
        payload["inputs"] = {k: str(v) for k, v in inputs.items()}
    try:
        res = requests.post(url, headers=headers, json=payload, timeout=12)
        if res.status_code in (201, 204):
            return True, ""
        return False, f"GitHub API エラー ({res.status_code}): {res.text[:200]}"
    except Exception as exc:
        return False, f"GitHub API 通信エラー: {exc}"


def format_ts_jst(ts) -> str:
    if not ts:
        return "未実行"
    try:
        return datetime.fromtimestamp(float(ts), tz=JST).strftime("%m/%d %H:%M")
    except Exception:
        return "不明"


SETUP_REQUIRED_HTML = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>初期設定が必要です - 監視サイト管理</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 24px; display: flex; min-height: 100vh; align-items: center; justify-content: center; box-sizing: border-box; }
  .card { max-width: 520px; width: 100%; background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 28px; box-shadow: 0 12px 32px rgba(0,0,0,0.35); }
  h1 { font-size: 20px; margin: 0 0 12px; color: #f8fafc; }
  p { line-height: 1.6; font-size: 14px; color: #cbd5e1; }
  code { background: #0f172a; padding: 2px 6px; border-radius: 4px; color: #38bdf8; }
</style>
</head>
<body>
  <div class="card">
    <h1>🔐 セキュリティ設定が未完了です</h1>
    <p>公開環境（Vercel）では管理画面を保護するため、環境変数 <code>ADMIN_PASSWORD</code> の設定が必須です。</p>
    <p>Vercel の <strong>Settings → Environment Variables</strong> に <code>ADMIN_PASSWORD</code>（および <code>DATABASE_URL</code>）を設定してから再デプロイしてください。</p>
  </div>
</body>
</html>"""


LOGIN_HTML = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ログイン - 監視サイト管理</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0f172a; color: #f8fafc; margin: 0; padding: 20px; display: flex; min-height: 100vh; align-items: center; justify-content: center; box-sizing: border-box; }
  .card { width: 100%; max-width: 380px; background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 28px; box-shadow: 0 12px 32px rgba(0,0,0,0.35); }
  h1 { font-size: 19px; margin: 0 0 6px; }
  .sub { font-size: 13px; color: #94a3b8; margin: 0 0 20px; }
  input[type="password"] { width: 100%; padding: 11px 12px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-size: 15px; box-sizing: border-box; margin-bottom: 14px; }
  input[type="password"]:focus { outline: none; border-color: #38bdf8; box-shadow: 0 0 0 2px rgba(56,189,248,0.2); }
  button { width: 100%; padding: 11px; border: none; border-radius: 8px; background: #2563eb; color: #fff; font-size: 15px; font-weight: 600; cursor: pointer; }
  button:hover { background: #1d4ed8; }
  .err { background: #450a0a; border: 1px solid #991b1b; color: #fecaca; padding: 10px 12px; border-radius: 8px; font-size: 13px; margin-bottom: 14px; }
</style>
</head>
<body>
  <div class="card">
    <h1>🔍 監視サイト管理</h1>
    <p class="sub">管理者パスワードを入力してください</p>
    {% if error %}
      <div class="err">{{ error }}</div>
    {% endif %}
    <form method="post" action="{{ url_for('login') }}">
      <input type="password" name="password" placeholder="ADMIN_PASSWORD" autofocus required>
      <button type="submit">ログイン</button>
    </form>
  </div>
</body>
</html>"""


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>監視サイト管理（クラウド版）</title>
<style>
  :root {
    --bg: #f1f5f9;
    --card: #ffffff;
    --text: #0f172a;
    --muted: #64748b;
    --border: #e2e8f0;
    --primary: #2563eb;
    --primary-hover: #1d4ed8;
    --ai: #7c3aed;
    --test: #0f766e;
    --run: #059669;
    --danger: #dc2626;
  }
  * { box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); margin: 0; padding: 16px; }
  .container { max-width: 1280px; margin: 0 auto; }
  .header { display: flex; flex-wrap: wrap; gap: 12px; justify-content: space-between; align-items: center; margin-bottom: 16px; }
  .header h1 { font-size: 20px; margin: 0; }
  .header-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .status-pills { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }
  .pill { font-size: 12px; font-weight: 600; padding: 5px 10px; border-radius: 999px; background: #fff; border: 1px solid var(--border); color: #334155; }
  .pill-ok { background: #ecfdf5; border-color: #a7f3d0; color: #065f46; }
  .pill-warn { background: #fffbeb; border-color: #fde68a; color: #92400e; }
  .stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 10px; margin-bottom: 18px; }
  .stat-card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; }
  .stat-label { font-size: 11px; color: var(--muted); font-weight: 600; }
  .stat-val { font-size: 22px; font-weight: 700; margin-top: 2px; }
  .stat-val.err { color: var(--danger); }
  .panel { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; margin-bottom: 18px; box-shadow: 0 1px 3px rgba(0,0,0,0.04); }
  .panel h2 { font-size: 15px; margin: 0 0 12px; }
  .form-grid { display: grid; grid-template-columns: repeat(12, 1fr); gap: 10px; margin-bottom: 10px; }
  .col-4 { grid-column: span 4; }
  .col-5 { grid-column: span 5; }
  .col-3 { grid-column: span 3; }
  .col-2 { grid-column: span 2; }
  .col-6 { grid-column: span 6; }
  .col-12 { grid-column: span 12; }
  input[type="text"], input[type="url"], input[type="number"], select {
    width: 100%; padding: 9px 11px; border: 1px solid #cbd5e1; border-radius: 7px; font-size: 14px; background: #fff;
  }
  input:focus, select:focus { outline: none; border-color: var(--primary); box-shadow: 0 0 0 2px rgba(37,99,235,0.15); }
  button, .btn {
    border: none; border-radius: 7px; padding: 9px 13px; font-size: 13px; font-weight: 600; cursor: pointer;
    background: var(--primary); color: #fff; text-decoration: none; display: inline-flex; align-items: center; justify-content: center; gap: 5px;
    white-space: nowrap;
  }
  button:hover, .btn:hover { background: var(--primary-hover); }
  button:disabled { opacity: 0.6; cursor: wait; }
  .btn-ai { background: var(--ai); }
  .btn-ai:hover { background: #6d28d9; }
  .btn-test { background: var(--test); }
  .btn-test:hover { background: #115e59; }
  .btn-run { background: var(--run); }
  .btn-run:hover { background: #047857; }
  .btn-muted { background: #475569; }
  .btn-muted:hover { background: #334155; }
  .btn-outline { background: #fff; color: #334155; border: 1px solid #cbd5e1; }
  .btn-outline:hover { background: #f8fafc; }
  .btn-danger { background: var(--danger); padding: 6px 10px; font-size: 12px; }
  .btn-danger:hover { background: #b91c1c; }
  .btn-sm { padding: 6px 9px; font-size: 12px; }
  .btn-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  details.adv { margin-top: 8px; margin-bottom: 12px; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; background: #f8fafc; }
  details.adv summary { cursor: pointer; font-size: 13px; font-weight: 600; color: #475569; }
  .adv-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 10px; margin-top: 10px; }
  .field label { display: block; font-size: 12px; font-weight: 600; color: #475569; margin-bottom: 4px; }
  .chk-row { display: flex; flex-wrap: wrap; gap: 16px; margin-top: 10px; font-size: 13px; }
  .chk-row label { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
  .status-box { margin-top: 10px; padding: 10px 12px; border-radius: 8px; font-size: 13px; display: none; white-space: pre-line; line-height: 1.5; }
  .status-ok { background: #ecfdf5; border: 1px solid #a7f3d0; color: #065f46; }
  .status-err { background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; }
  .status-info { background: #eff6ff; border: 1px solid #bfdbfe; color: #1e40af; }
  .table-wrap { overflow-x: auto; -webkit-overflow-scrolling: touch; }
  table { width: 100%; border-collapse: collapse; min-width: 820px; font-size: 13px; }
  th, td { padding: 10px 8px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: middle; }
  th { background: #f8fafc; color: #475569; font-weight: 600; font-size: 12px; }
  .site-name { font-weight: 600; color: #0f172a; }
  .site-link { color: var(--primary); font-size: 12px; text-decoration: none; }
  .sel-code { background: #f1f5f9; color: #be123c; padding: 2px 6px; border-radius: 4px; font-size: 11px; display: inline-block; max-width: 240px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; vertical-align: middle; }
  .badge { display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: 600; margin: 1px 2px 1px 0; }
  .b-shopify { background: #dcfce7; color: #166534; }
  .b-acrnm { background: #dbeafe; color: #1e40af; }
  .b-css { background: #e0e7ff; color: #3730a3; }
  .b-pending { background: #fef3c7; color: #92400e; }
  .b-any { background: #fef3c7; color: #92400e; }
  .b-kw { background: #ede9fe; color: #5b21b6; }
  .b-wh { background: #cffafe; color: #155e75; }
  .b-fail { background: #fee2e2; color: #b91c1c; }
  .b-paused { background: #e2e8f0; color: #475569; }
  .err-reason { font-size: 11px; color: #b91c1c; max-width: 190px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; margin-top: 3px; }
  .b-ok { background: #dcfce7; color: #166534; }
  .nav-tabs { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 14px; }
  .nav-tab { padding: 8px 14px; border-radius: 8px; font-size: 13px; font-weight: 600; text-decoration: none; background: #fff; color: #334155; border: 1px solid var(--border); }
  .nav-tab.active { background: var(--primary); color: #fff; border-color: var(--primary); }
  .actions { display: flex; gap: 6px; justify-content: flex-end; flex-wrap: nowrap; }
  @media (max-width: 768px) {
    body { padding: 10px; }
    .panel { padding: 14px; }
    .col-4, .col-5, .col-3, .col-2, .col-6 { grid-column: span 12; }
    .header h1 { font-size: 17px; }
  }
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <h1>🔍 監視サイト管理（クラウド版）</h1>
    <div class="header-actions">
      <button type="button" id="btn_auto_repair" class="btn-ai" onclick="runAutoRepair()">🔧 自動修復を実行</button>
      <button type="button" id="btn_run_now" class="btn-run" onclick="runMonitorNow()">▶️ 今すぐ監視実行</button>
      {% if auth_enabled %}
        <a href="{{ url_for('logout') }}" class="btn btn-outline btn-sm">ログアウト</a>
      {% endif %}
    </div>
  </div>

  <div class="nav-tabs">
    <a href="{{ url_for('index') }}" class="nav-tab active">🛒 ECサイト監視</a>
    <a href="{{ url_for('rss_index') }}" class="nav-tab">📰 海外ニュースRSS</a>
  </div>

  <div class="status-pills">
    <span class="pill {{ 'pill-ok' if db_mode == 'postgres' else 'pill-warn' }}">
      🗄️ DB: {{ 'Supabase PostgreSQL' if db_mode == 'postgres' else 'SQLite (ローカル)' }}
    </span>
    <span class="pill {{ 'pill-ok' if has_actions else 'pill-warn' }}">
      ⚙️ GitHub Actions: {{ '連携済み' if has_actions else '未設定（GITHUB_TOKEN/REPO）' }}
    </span>
    <span class="pill {{ 'pill-ok' if auth_enabled else 'pill-warn' }}">
      🔐 認証: {{ '有効' if auth_enabled else '無効（ローカルモード）' }}
    </span>
  </div>
  <div id="global_status" class="status-box" style="margin-bottom: 14px;"></div>

  <div class="stats">
    <div class="stat-card"><div class="stat-label">監視サイト数</div><div class="stat-val">{{ stats.total }}</div></div>
    <div class="stat-card"><div class="stat-label">高速HTTP (Shopify/ACRNM)</div><div class="stat-val">{{ stats.fast_http }}</div></div>
    <div class="stat-card"><div class="stat-label">Playwright (CSS)</div><div class="stat-val">{{ stats.playwright }}</div></div>
    <div class="stat-card"><div class="stat-label">失敗中サイト</div><div class="stat-val {{ 'err' if stats.failing > 0 else '' }}">{{ stats.failing }}</div></div>
    <div class="stat-card"><div class="stat-label">既出アイテム累計</div><div class="stat-val">{{ stats.seen_total }}</div></div>
  </div>

  <div class="panel">
    <h2>➕ 新規サイト追加</h2>
    <form action="{{ url_for('add_site') }}" method="post">
      <div class="form-grid">
        <div class="col-4"><input type="text" name="site_name" placeholder="サイト名 (例: NUBIAN NEW)" required></div>
        <div class="col-5"><input type="url" id="add_url" name="url" placeholder="https://..." required></div>
        <div class="col-3 btn-row">
          <button type="button" id="btn_ai_add" class="btn-ai" style="width:100%;" onclick="detectSelector('add_url', 'add_selector', 'add_status', 'btn_ai_add')">🤖 AIで自動判定</button>
        </div>
        <div class="col-5"><input type="text" id="add_selector" name="selector" placeholder="CSSセレクタ / __SHOPIFY_JSON__ / .__pending_ai_detect__" required></div>
        <div class="col-3">
          <select name="mode">
            <option value="new_only" selected>新商品＋再入荷/値下げ</option>
            <option value="any_change">全変更通知(単一商品向け)</option>
          </select>
        </div>
        <div class="col-2"><input type="number" name="timeout_ms" placeholder="タイムアウト(ms)" value="10000" required></div>
        <div class="col-2"><input type="number" name="interval_sec" placeholder="間隔(秒)" value="600" required></div>
      </div>

      <details class="adv">
        <summary>⚙️ せどり向け詳細オプション（キーワード絞込・専用Webhook・再入荷設定）</summary>
        <div class="adv-grid">
          <div class="field"><label>必須キーワード（カンマ区切り・空なら全件）</label><input type="text" name="filter_keywords" placeholder="例: nike, supreme, 限定"></div>
          <div class="field"><label>優先通知キーワード（@here付き等で即通知）</label><input type="text" name="priority_keywords" placeholder="例: travis, dunk, box logo"></div>
          <div class="field"><label>除外キーワード（ブラックリスト）</label><input type="text" name="exclude_keywords" placeholder="例: ステッカー, ソックス, kids"></div>
          <div class="field"><label>サイト別 Webhook URL（空なら環境変数を使用）</label><input type="url" name="webhook_url" placeholder="https://discord.com/api/webhooks/..."></div>
          <div class="field"><label>優先通知用 Webhook URL（空なら環境変数/通常先）</label><input type="url" name="priority_webhook_url" placeholder="https://discord.com/api/webhooks/..."></div>
        </div>
        <div class="chk-row">
          <label><input type="checkbox" name="notify_restock" value="1" checked> 再入荷・値下げ(5%以上)も通知</label>
          <label><input type="checkbox" name="notify_sold_out_new" value="1"> 初回から売り切れの新商品も通知</label>
        </div>
      </details>

      <div class="btn-row">
        <button type="button" id="btn_test_add" class="btn-test" onclick="testSelector('add_url', 'add_selector', 'add_status', 'btn_test_add')">🧪 テスト取得</button>
        <button type="submit">💾 登録する</button>
      </div>
    </form>
    <div id="add_status" class="status-box"></div>
  </div>

  <div class="panel">
    <h2>📋 登録サイト一覧 ({{ sites|length }}件)</h2>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>ID</th>
            <th>サイト名 / URL</th>
            <th>方式 / 設定</th>
            <th>セレクタ</th>
            <th>既出</th>
            <th>間隔</th>
            <th>最終チェック (JST)</th>
            <th>状態</th>
            <th style="text-align:right;">操作</th>
          </tr>
        </thead>
        <tbody>
          {% for s in sites %}
          <tr>
            <td>{{ s.id }}</td>
            <td>
              <div class="site-name">{{ s.site_name }}</div>
              <a class="site-link" href="{{ s.url }}" target="_blank" rel="noopener noreferrer">サイトを開く ↗</a>
            </td>
            <td>
              {% if s.selector == '__SHOPIFY_JSON__' %}
                <span class="badge b-shopify">Shopify</span>
              {% elif s.selector == '__ACRNM_PRODUCT__' %}
                <span class="badge b-acrnm">ACRONYM</span>
              {% elif s.selector == '.__pending_ai_detect__' %}
                <span class="badge b-pending">AI判定待ち</span>
              {% else %}
                <span class="badge b-css">CSS</span>
              {% endif %}
              {% if s.mode == 'any_change' %}<span class="badge b-any">全変更</span>{% endif %}
              {% if s.has_kw %}<span class="badge b-kw">KW</span>{% endif %}
              {% if s.has_wh %}<span class="badge b-wh">WH</span>{% endif %}
            </td>
            <td><span class="sel-code" title="{{ s.selector }}">{{ s.selector }}</span></td>
            <td>{{ s.seen_cnt }}</td>
            <td>{{ s.interval_sec }}s</td>
            <td>{{ s.last_checked_str }}</td>
            <td>
              {% if s.paused %}
                <span class="badge b-paused">一時停止</span>
              {% elif s.fail_count > 0 %}
                <span class="badge b-fail">失敗 {{ s.fail_count }}</span>
                {% if s.last_error %}
                  <div class="err-reason" title="{{ s.last_error }}">{{ s.last_error[:45] }}</div>
                {% endif %}
              {% else %}
                <span class="badge b-ok">正常</span>
              {% endif %}
            </td>
            <td>
              <div class="actions">
                <a href="{{ url_for('edit_site', site_id=s.id) }}" class="btn btn-muted btn-sm">編集</a>
                <form action="{{ url_for('toggle_pause', site_id=s.id) }}" method="post" style="margin:0;">
                  <button type="submit" class="btn-outline btn-sm" title="{{ '監視を再開' if s.paused else '監視を一時停止（既出履歴は保持）' }}">{{ '▶️ 再開' if s.paused else '⏸️ 停止' }}</button>
                </form>
                {% if s.fail_count > 0 %}
                <form action="{{ url_for('reset_fail', site_id=s.id) }}" method="post" style="margin:0;">
                  <button type="submit" class="btn-outline btn-sm" title="失敗回数を0にリセット">リセット</button>
                </form>
                {% endif %}
                <form action="{{ url_for('delete_site', site_id=s.id) }}" method="post" style="margin:0;" onsubmit="return confirm('「{{ s.site_name }}」を削除しますか？');">
                  <button type="submit" class="btn-danger">削除</button>
                </form>
              </div>
            </td>
          </tr>
          {% endfor %}
        </tbody>
      </table>
    </div>
  </div>
</div>

<script>
function setStatus(id, kind, msg) {
  const el = document.getElementById(id);
  if (!el) return;
  el.style.display = 'block';
  el.className = 'status-box ' + (kind === 'ok' ? 'status-ok' : kind === 'err' ? 'status-err' : 'status-info');
  el.textContent = msg;
}

async function pollJob(jobId, statusId, selInputId, modeLabel) {
  const maxAttempts = 30; // 3s * 30 = 90s
  for (let i = 1; i <= maxAttempts; i++) {
    await new Promise(r => setTimeout(r, 3000));
    let data;
    try {
      const resp = await fetch(`/api/job/${jobId}`);
      data = await resp.json();
    } catch (e) {
      setStatus(statusId, 'info', `⏳ ${modeLabel}ジョブ確認中... (再試行 ${i}/${maxAttempts})`);
      continue;
    }
    if (!data.ok && data.error) {
      setStatus(statusId, 'err', `❌ ${data.error}`);
      return;
    }
    const job = data.job;
    if (!job) continue;
    if (job.status === 'done') {
      const res = job.result || {};
      if (selInputId && res.selector) {
        document.getElementById(selInputId).value = res.selector;
      }
      const samples = (res.samples || []).slice(0, 3).map(x => `  ・${x}`).join('\n');
      let msg = res.selector
        ? `✅ AI自動判定完了: ${res.selector}（${res.count ?? 0}件検出）`
        : `✅ テスト成功: ${res.count ?? 0}件取得`;
      if (res.reason) msg += `\n理由: ${res.reason}`;
      if (samples) msg += `\nサンプル:\n${samples}`;
      setStatus(statusId, 'ok', msg);
      return;
    }
    if (job.status === 'error') {
      const errMsg = (job.result && job.result.error) || '処理に失敗しました';
      setStatus(statusId, 'err', `❌ ${modeLabel}失敗: ${errMsg}`);
      return;
    }
    setStatus(statusId, 'info', `⏳ GitHub Actions 上で${modeLabel}を実行中... (${i * 3}秒経過 / status=${job.status})`);
  }
  setStatus(statusId, 'info', '⌛ ジョブ実行に時間がかかっています。しばらく待ってから再度確認してください。');
}

async function detectSelector(urlId, selId, statusId, btnId) {
  const url = document.getElementById(urlId).value.trim();
  if (!url) { setStatus(statusId, 'err', 'URLを入力してください。'); return; }
  const btn = document.getElementById(btnId);
  btn.disabled = true;
  setStatus(statusId, 'info', '🤖 セレクタを判定中...');
  try {
    const resp = await fetch('/api/detect_selector', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({url})
    });
    const data = await resp.json();
    if (data.queued && data.job_id) {
      setStatus(statusId, 'info', `⏳ Playwrightが必要なサイトのため GitHub Actions ジョブ (#${data.job_id}) を起動しました。完了を待機中...`);
      await pollJob(data.job_id, statusId, selId, 'AI自動判定');
    } else if (data.ok) {
      document.getElementById(selId).value = data.selector || '';
      const samples = (data.samples || []).slice(0, 3).map(x => `  ・${x}`).join('\n');
      setStatus(statusId, 'ok', `✅ 判定成功: ${data.selector}（${data.count ?? 0}件検出）\n${data.reason || ''}${samples ? '\nサンプル:\n' + samples : ''}`);
    } else {
      if (data.suggest_pending) {
        document.getElementById(selId).value = '.__pending_ai_detect__';
      }
      setStatus(statusId, 'err', `⚠️ ${data.error || '判定に失敗しました'}`);
    }
  } catch (e) {
    setStatus(statusId, 'err', `❌ 通信エラー: ${e}`);
  } finally {
    btn.disabled = false;
  }
}

async function testSelector(urlId, selId, statusId, btnId) {
  const url = document.getElementById(urlId).value.trim();
  const selector = document.getElementById(selId).value.trim();
  if (!url || !selector) { setStatus(statusId, 'err', 'URLとセレクタを入力してください。'); return; }
  const btn = document.getElementById(btnId);
  btn.disabled = true;
  setStatus(statusId, 'info', '🧪 取得テスト中...');
  try {
    const resp = await fetch('/api/test_selector', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({url, selector})
    });
    const data = await resp.json();
    if (data.queued && data.job_id) {
      setStatus(statusId, 'info', `⏳ Playwrightが必要なサイトのため GitHub Actions ジョブ (#${data.job_id}) を起動しました。完了を待機中...`);
      await pollJob(data.job_id, statusId, null, 'テスト取得');
    } else if (data.ok) {
      const samples = (data.samples || []).slice(0, 3).map(x => `  ・${x}`).join('\n');
      setStatus(statusId, 'ok', `✅ テスト成功: ${data.count ?? 0}件取得${samples ? '\nサンプル:\n' + samples : ''}`);
    } else {
      setStatus(statusId, 'err', `⚠️ ${data.error || 'テストに失敗しました'}`);
    }
  } catch (e) {
    setStatus(statusId, 'err', `❌ 通信エラー: ${e}`);
  } finally {
    btn.disabled = false;
  }
}

async function runMonitorNow() {
  const btn = document.getElementById('btn_run_now');
  btn.disabled = true;
  setStatus('global_status', 'info', '⏳ GitHub Actions へ即時監視リクエストを送信中...');
  try {
    const resp = await fetch('/api/run_now', {method: 'POST'});
    const data = await resp.json();
    if (data.ok) {
      setStatus('global_status', 'ok', `✅ ${data.message}`);
    } else {
      setStatus('global_status', 'err', `⚠️ ${data.error}`);
    }
  } catch (e) {
    setStatus('global_status', 'err', `❌ 通信エラー: ${e}`);
  } finally {
    btn.disabled = false;
  }
}

async function runAutoRepair() {
  const btn = document.getElementById('btn_auto_repair');
  btn.disabled = true;
  setStatus('global_status', 'info', '⏳ GitHub Actions へ自動修復リクエストを送信中...');
  try {
    const resp = await fetch('/api/auto_repair', {method: 'POST'});
    const data = await resp.json();
    if (data.ok) {
      setStatus('global_status', 'ok', `✅ ${data.message}`);
    } else {
      setStatus('global_status', 'err', `⚠️ ${data.error}`);
    }
  } catch (e) {
    setStatus('global_status', 'err', `❌ 通信エラー: ${e}`);
  } finally {
    btn.disabled = false;
  }
}
</script>
</body>
</html>"""


EDIT_HTML = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>サイト編集 - 監視サイト管理</title>
<style>
  * { box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f1f5f9; color: #0f172a; margin: 0; padding: 16px; }
  .card { max-width: 720px; margin: 0 auto; background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 22px; }
  h1 { font-size: 18px; margin: 0 0 16px; }
  .field { margin-bottom: 12px; }
  label { display: block; font-size: 12px; font-weight: 600; color: #475569; margin-bottom: 4px; }
  input[type="text"], input[type="url"], input[type="number"], select {
    width: 100%; padding: 9px 11px; border: 1px solid #cbd5e1; border-radius: 7px; font-size: 14px;
  }
  .row { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px; }
  .chk { display: flex; flex-wrap: wrap; gap: 16px; margin: 12px 0; font-size: 13px; }
  .chk label { display: inline-flex; align-items: center; gap: 6px; margin: 0; cursor: pointer; font-weight: 500; }
  .btn-row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 16px; }
  button, .btn { border: none; border-radius: 7px; padding: 9px 14px; font-size: 13px; font-weight: 600; cursor: pointer; background: #2563eb; color: #fff; text-decoration: none; }
  .btn-outline { background: #fff; color: #334155; border: 1px solid #cbd5e1; }
  .btn-ai { background: #7c3aed; }
  .btn-test { background: #0f766e; }
  .status-box { margin-top: 10px; padding: 10px 12px; border-radius: 8px; font-size: 13px; display: none; white-space: pre-line; }
  .status-ok { background: #ecfdf5; border: 1px solid #a7f3d0; color: #065f46; }
  .status-err { background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; }
  .status-info { background: #eff6ff; border: 1px solid #bfdbfe; color: #1e40af; }
  .note { font-size: 12px; color: #64748b; margin-top: 4px; }
</style>
</head>
<body>
<div class="card">
  <h1>✏️ 監視サイト編集 (ID: {{ site.id }})</h1>
  <form method="post">
    <div class="field"><label>サイト名</label><input type="text" name="site_name" value="{{ site.site_name }}" required></div>
    <div class="field"><label>URL</label><input type="url" id="edit_url" name="url" value="{{ site.url }}" required></div>
    <div class="field">
      <label>セレクタ / モード指定</label>
      <input type="text" id="edit_selector" name="selector" value="{{ site.selector }}" required>
      <div class="note">※ URL またはセレクタを変更すると、既出履歴（seen_items）とキャッシュがリセットされ次回巡回が基準登録になります。</div>
    </div>
    <div class="btn-row" style="margin-top:6px; margin-bottom:14px;">
      <button type="button" id="btn_ai_edit" class="btn-ai" onclick="detectSelector('edit_url','edit_selector','edit_status','btn_ai_edit')">🤖 AIで自動判定</button>
      <button type="button" id="btn_test_edit" class="btn-test" onclick="testSelector('edit_url','edit_selector','edit_status','btn_test_edit')">🧪 テスト取得</button>
    </div>
    <div id="edit_status" class="status-box" style="margin-bottom:14px;"></div>

    <div class="row">
      <div class="field">
        <label>監視モード</label>
        <select name="mode">
          <option value="new_only" {{ 'selected' if site.mode == 'new_only' else '' }}>新商品＋再入荷/値下げ</option>
          <option value="any_change" {{ 'selected' if site.mode == 'any_change' else '' }}>全変更通知(単一商品向け)</option>
        </select>
      </div>
      <div class="field"><label>タイムアウト(ms)</label><input type="number" name="timeout_ms" value="{{ site.timeout_ms }}" required></div>
      <div class="field"><label>監視間隔(秒)</label><input type="number" name="interval_sec" value="{{ site.interval_sec }}" required></div>
    </div>

    <div class="field"><label>必須キーワード（カンマ区切り・空なら全件）</label><input type="text" name="filter_keywords" value="{{ site.filter_keywords }}"></div>
    <div class="field"><label>優先通知キーワード</label><input type="text" name="priority_keywords" value="{{ site.priority_keywords }}"></div>
    <div class="field"><label>除外キーワード</label><input type="text" name="exclude_keywords" value="{{ site.exclude_keywords }}"></div>
    <div class="field"><label>サイト別 Webhook URL</label><input type="url" name="webhook_url" value="{{ site.webhook_url }}"></div>
    <div class="field"><label>優先通知用 Webhook URL</label><input type="url" name="priority_webhook_url" value="{{ site.priority_webhook_url }}"></div>

    <div class="chk">
      <label><input type="checkbox" name="notify_restock" value="1" {{ 'checked' if site.notify_restock else '' }}> 再入荷・値下げ(5%以上)も通知</label>
      <label><input type="checkbox" name="notify_sold_out_new" value="1" {{ 'checked' if site.notify_sold_out_new else '' }}> 初回から売り切れの新商品も通知</label>
    </div>

    <div class="btn-row">
      <button type="submit">💾 更新を保存</button>
      <a href="{{ url_for('index') }}" class="btn btn-outline">一覧へ戻る</a>
    </div>
  </form>
</div>
<script>
function setStatus(id, kind, msg) {
  const el = document.getElementById(id);
  el.style.display = 'block';
  el.className = 'status-box ' + (kind === 'ok' ? 'status-ok' : kind === 'err' ? 'status-err' : 'status-info');
  el.textContent = msg;
}
async function pollJob(jobId, statusId, selInputId, modeLabel) {
  for (let i = 1; i <= 30; i++) {
    await new Promise(r => setTimeout(r, 3000));
    const resp = await fetch(`/api/job/${jobId}`);
    const data = await resp.json();
    const job = data.job;
    if (!job) continue;
    if (job.status === 'done') {
      const res = job.result || {};
      if (selInputId && res.selector) document.getElementById(selInputId).value = res.selector;
      setStatus(statusId, 'ok', `✅ ${modeLabel}完了 (${res.count ?? 0}件)${res.selector ? ' : ' + res.selector : ''}`);
      return;
    }
    if (job.status === 'error') {
      setStatus(statusId, 'err', `❌ ${(job.result && job.result.error) || '失敗しました'}`);
      return;
    }
    setStatus(statusId, 'info', `⏳ 実行中... (${i * 3}秒経過)`);
  }
}
async function detectSelector(urlId, selId, statusId, btnId) {
  const url = document.getElementById(urlId).value.trim();
  const btn = document.getElementById(btnId);
  btn.disabled = true;
  setStatus(statusId, 'info', '🤖 判定中...');
  try {
    const resp = await fetch('/api/detect_selector', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({url})});
    const data = await resp.json();
    if (data.queued && data.job_id) {
      await pollJob(data.job_id, statusId, selId, 'AI自動判定');
    } else if (data.ok) {
      document.getElementById(selId).value = data.selector || '';
      setStatus(statusId, 'ok', `✅ ${data.selector} (${data.count ?? 0}件)`);
    } else {
      if (data.suggest_pending) document.getElementById(selId).value = '.__pending_ai_detect__';
      setStatus(statusId, 'err', `⚠️ ${data.error || '失敗'}`);
    }
  } finally { btn.disabled = false; }
}
async function testSelector(urlId, selId, statusId, btnId) {
  const url = document.getElementById(urlId).value.trim();
  const selector = document.getElementById(selId).value.trim();
  const btn = document.getElementById(btnId);
  btn.disabled = true;
  setStatus(statusId, 'info', '🧪 テスト中...');
  try {
    const resp = await fetch('/api/test_selector', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({url, selector})});
    const data = await resp.json();
    if (data.queued && data.job_id) {
      await pollJob(data.job_id, statusId, null, 'テスト取得');
    } else if (data.ok) {
      setStatus(statusId, 'ok', `✅ テスト成功 (${data.count ?? 0}件)`);
    } else {
      setStatus(statusId, 'err', `⚠️ ${data.error || '失敗'}`);
    }
  } finally { btn.disabled = false; }
}
</script>
</body>
</html>"""


@app.before_request
def enforce_auth():
    path = request.path or "/"
    if path == "/api/health":
        return None
    if _is_vercel() and not _get_admin_password():
        if _is_api_route(path):
            return jsonify({"ok": False, "error": "ADMIN_PASSWORD が未設定です"}), 503
        return make_response(SETUP_REQUIRED_HTML, 503)
    if path in ("/login", "/logout"):
        return None
    if not _is_authenticated():
        if _is_api_route(path):
            return jsonify({"ok": False, "error": "認証が必要です"}), 401
        return redirect(url_for("login"))
    return None


@app.route("/login", methods=["GET", "POST"])
def login():
    if not _get_admin_password():
        return redirect(url_for("index"))
    error = ""
    if request.method == "POST":
        password = request.form.get("password", "")
        if hmac.compare_digest(password, _get_admin_password()):
            token = _sign_session_token(int(time.time()) + SESSION_MAX_AGE_SEC)
            resp = make_response(redirect(url_for("index")))
            resp.set_cookie(
                SESSION_COOKIE_NAME,
                token,
                max_age=SESSION_MAX_AGE_SEC,
                httponly=True,
                samesite="Lax",
                secure=_is_vercel() or request.is_secure,
            )
            return resp
        error = "パスワードが正しくありません。"
    return render_template_string(LOGIN_HTML, error=error)


@app.route("/logout", methods=["GET", "POST"])
def logout():
    resp = make_response(redirect(url_for("login")))
    resp.delete_cookie(SESSION_COOKIE_NAME)
    return resp


@app.route("/api/health", methods=["GET"])
def api_health():
    mode = "postgres" if db.is_postgres() else "sqlite"
    try:
        with closing(db.connect_db(monitor.DB_FILE)) as conn:
            conn.execute("SELECT 1").fetchone()
        return jsonify({"ok": True, "db": mode})
    except Exception as exc:
        return jsonify({"ok": False, "db": mode, "error": str(exc)[:180]}), 500


@app.route("/")
def index():
    with closing(db.connect_db(monitor.DB_FILE)) as conn:
        db.prepare_db(conn)
        rows = conn.execute(
            """
            SELECT s.id, s.site_name, s.url, s.selector,
                   COALESCE(s.timeout_ms, 10000), COALESCE(s.interval_sec, 600),
                   COALESCE(s.mode, 'new_only'),
                   (SELECT COUNT(*) FROM seen_items si WHERE si.site_id = s.id) AS seen_cnt,
                   COALESCE(s.last_checked, 0),
                   COALESCE(s.fail_count, 0),
                   COALESCE(s.notify_restock, 1),
                   COALESCE(s.filter_keywords, ''),
                   COALESCE(s.priority_keywords, ''),
                   COALESCE(s.exclude_keywords, ''),
                   COALESCE(s.webhook_url, ''),
                   COALESCE(s.priority_webhook_url, ''),
                   COALESCE(s.last_error, ''),
                   COALESCE(s.paused, 0)
            FROM sites s
            ORDER BY s.id DESC
            """
        ).fetchall()

        sites = []
        fast_http_cnt = 0
        failing_cnt = 0
        seen_total = 0
        for r in rows:
            sel = (r[3] or "").strip()
            paused_flag = bool(int(r[17] or 0))
            if sel in (monitor.SHOPIFY_MARKER, monitor.ACRNM_MARKER):
                fast_http_cnt += 1
            if not paused_flag and int(r[9] or 0) > 0:
                failing_cnt += 1
            seen_total += int(r[7] or 0)
            has_kw = bool((r[11] or "").strip() or (r[12] or "").strip() or (r[13] or "").strip())
            has_wh = bool((r[14] or "").strip() or (r[15] or "").strip())
            sites.append(
                {
                    "id": r[0],
                    "site_name": r[1] or "",
                    "url": r[2] or "",
                    "selector": sel,
                    "timeout_ms": int(r[4] or 10000),
                    "interval_sec": int(r[5] or 600),
                    "mode": r[6] or "new_only",
                    "seen_cnt": int(r[7] or 0),
                    "last_checked_str": format_ts_jst(r[8]),
                    "fail_count": int(r[9] or 0),
                    "has_kw": has_kw,
                    "has_wh": has_wh,
                    "last_error": r[16] or "",
                    "paused": paused_flag,
                }
            )

    stats = {
        "total": len(sites),
        "fast_http": fast_http_cnt,
        "playwright": len(sites) - fast_http_cnt,
        "failing": failing_cnt,
        "seen_total": seen_total,
    }
    return render_template_string(
        INDEX_HTML,
        sites=sites,
        stats=stats,
        db_mode="postgres" if db.is_postgres() else "sqlite",
        has_actions=_has_github_actions(),
        auth_enabled=bool(_get_admin_password()),
    )


@app.route("/add", methods=["POST"])
def add_site():
    site_name = request.form["site_name"].strip()
    url = request.form["url"].strip()
    selector = request.form["selector"].strip()
    mode = request.form.get("mode", "new_only")
    timeout_ms = request.form.get("timeout_ms", 10000, type=int)
    interval_sec = request.form.get("interval_sec", 600, type=int)
    filter_keywords = request.form.get("filter_keywords", "").strip()
    priority_keywords = request.form.get("priority_keywords", "").strip()
    exclude_keywords = request.form.get("exclude_keywords", "").strip()
    webhook_url = request.form.get("webhook_url", "").strip()
    priority_webhook_url = request.form.get("priority_webhook_url", "").strip()
    notify_restock = 1 if request.form.get("notify_restock") == "1" else 0
    notify_sold_out_new = 1 if request.form.get("notify_sold_out_new") == "1" else 0

    with closing(db.connect_db(monitor.DB_FILE)) as conn:
        db.prepare_db(conn)
        try:
            conn.execute(
                """
                INSERT INTO sites (
                    site_name, url, selector, timeout_ms, interval_sec, last_checked, mode,
                    filter_keywords, priority_keywords, exclude_keywords,
                    notify_restock, notify_sold_out_new, webhook_url, priority_webhook_url
                )
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    site_name, url, selector, timeout_ms, interval_sec, mode,
                    filter_keywords, priority_keywords, exclude_keywords,
                    notify_restock, notify_sold_out_new, webhook_url, priority_webhook_url,
                ),
            )
            conn.commit()
        except db.DBIntegrityError:
            conn.rollback()
    return redirect(url_for("index"))


@app.route("/edit/<int:site_id>", methods=["GET", "POST"])
def edit_site(site_id: int):
    with closing(db.connect_db(monitor.DB_FILE)) as conn:
        db.prepare_db(conn)
        if request.method == "POST":
            site_name = request.form["site_name"].strip()
            url = request.form["url"].strip()
            selector = request.form["selector"].strip()
            mode = request.form.get("mode", "new_only")
            timeout_ms = request.form.get("timeout_ms", 10000, type=int)
            interval_sec = request.form.get("interval_sec", 600, type=int)
            filter_keywords = request.form.get("filter_keywords", "").strip()
            priority_keywords = request.form.get("priority_keywords", "").strip()
            exclude_keywords = request.form.get("exclude_keywords", "").strip()
            webhook_url = request.form.get("webhook_url", "").strip()
            priority_webhook_url = request.form.get("priority_webhook_url", "").strip()
            notify_restock = 1 if request.form.get("notify_restock") == "1" else 0
            notify_sold_out_new = 1 if request.form.get("notify_sold_out_new") == "1" else 0

            prev = conn.execute("SELECT url, selector FROM sites WHERE id = ?", (site_id,)).fetchone()
            changed_target = prev and (prev[0] != url or prev[1] != selector)

            try:
                if changed_target:
                    conn.execute("DELETE FROM seen_items WHERE site_id = ?", (site_id,))
                    conn.execute(
                        """
                        UPDATE sites
                        SET site_name = ?, url = ?, selector = ?, timeout_ms = ?,
                            interval_sec = ?, mode = ?, last_value = NULL, fail_count = 0, last_checked = 0,
                            filter_keywords = ?, priority_keywords = ?, exclude_keywords = ?,
                            notify_restock = ?, notify_sold_out_new = ?,
                            webhook_url = ?, priority_webhook_url = ?,
                            etag = '', last_modified = '', last_repair_attempt = 0
                        WHERE id = ?
                        """,
                        (
                            site_name, url, selector, timeout_ms, interval_sec, mode,
                            filter_keywords, priority_keywords, exclude_keywords,
                            notify_restock, notify_sold_out_new, webhook_url, priority_webhook_url,
                            site_id,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE sites
                        SET site_name = ?, timeout_ms = ?, interval_sec = ?, mode = ?,
                            filter_keywords = ?, priority_keywords = ?, exclude_keywords = ?,
                            notify_restock = ?, notify_sold_out_new = ?,
                            webhook_url = ?, priority_webhook_url = ?
                        WHERE id = ?
                        """,
                        (
                            site_name, timeout_ms, interval_sec, mode,
                            filter_keywords, priority_keywords, exclude_keywords,
                            notify_restock, notify_sold_out_new, webhook_url, priority_webhook_url,
                            site_id,
                        ),
                    )
                conn.commit()
            except db.DBIntegrityError:
                conn.rollback()
            return redirect(url_for("index"))

        row = conn.execute(
            """
            SELECT id, site_name, url, selector,
                   COALESCE(timeout_ms, 10000), COALESCE(interval_sec, 600),
                   COALESCE(mode, 'new_only'),
                   COALESCE(filter_keywords, ''), COALESCE(priority_keywords, ''),
                   COALESCE(exclude_keywords, ''), COALESCE(notify_restock, 1),
                   COALESCE(notify_sold_out_new, 0), COALESCE(webhook_url, ''),
                   COALESCE(priority_webhook_url, '')
            FROM sites WHERE id = ?
            """,
            (site_id,),
        ).fetchone()

    if not row:
        return redirect(url_for("index"))

    site = {
        "id": row[0],
        "site_name": row[1] or "",
        "url": row[2] or "",
        "selector": row[3] or "",
        "timeout_ms": int(row[4] or 10000),
        "interval_sec": int(row[5] or 600),
        "mode": row[6] or "new_only",
        "filter_keywords": row[7] or "",
        "priority_keywords": row[8] or "",
        "exclude_keywords": row[9] or "",
        "notify_restock": int(row[10] or 0),
        "notify_sold_out_new": int(row[11] or 0),
        "webhook_url": row[12] or "",
        "priority_webhook_url": row[13] or "",
    }
    return render_template_string(EDIT_HTML, site=site)


@app.route("/reset_fail/<int:site_id>", methods=["POST"])
def reset_fail(site_id: int):
    with closing(db.connect_db(monitor.DB_FILE)) as conn:
        db.prepare_db(conn)
        conn.execute(
            "UPDATE sites SET fail_count = 0, last_repair_attempt = 0, last_error = '' WHERE id = ?",
            (site_id,),
        )
        conn.commit()
    return redirect(url_for("index"))


@app.route("/toggle_pause/<int:site_id>", methods=["POST"])
def toggle_pause(site_id: int):
    with closing(db.connect_db(monitor.DB_FILE)) as conn:
        db.prepare_db(conn)
        row = conn.execute("SELECT COALESCE(paused, 0) FROM sites WHERE id = ?", (site_id,)).fetchone()
        if row is not None:
            new_paused = 0 if int(row[0] or 0) else 1
            conn.execute("UPDATE sites SET paused = ? WHERE id = ?", (new_paused, site_id))
            conn.commit()
    return redirect(url_for("index"))


@app.route("/delete/<int:site_id>", methods=["POST"])
def delete_site(site_id: int):
    with closing(db.connect_db(monitor.DB_FILE)) as conn:
        db.prepare_db(conn)
        conn.execute("DELETE FROM seen_items WHERE site_id = ?", (site_id,))
        conn.execute("DELETE FROM sites WHERE id = ?", (site_id,))
        conn.commit()
    return redirect(url_for("index"))


@app.route("/api/run_now", methods=["POST"])
def api_run_now():
    if not _has_github_actions():
        return jsonify({
            "ok": False,
            "error": "GITHUB_TOKEN と GITHUB_REPO をVercelの環境変数に設定すると手動実行できます。",
        }), 400
    ok, err = _dispatch_github_workflow("monitor.yml", {"force": "true"})
    if not ok:
        return jsonify({"ok": False, "error": err}), 502
    return jsonify({
        "ok": True,
        "message": "GitHub Actions で全サイト即時監視を開始しました（数十秒〜数分で結果が反映されます）。",
    })


@app.route("/api/auto_repair", methods=["POST"])
def api_auto_repair():
    if not _has_github_actions():
        return jsonify({
            "ok": False,
            "error": "GITHUB_TOKEN と GITHUB_REPO をVercelの環境変数に設定すると手動実行できます。",
        }), 400
    ok, err = _dispatch_github_workflow("auto-repair.yml", {"min_fail": "1", "notify_all": "true"})
    if not ok:
        return jsonify({"ok": False, "error": err}), 502
    return jsonify({
        "ok": True,
        "message": "GitHub Actions で失敗サイトの自動修復を開始しました（完了後にDiscordと画面へ反映されます）。",
    })


def _queue_playwright_job(job_type: str, url: str, selector: str = ""):
    if not _has_github_actions():
        return jsonify({
            "ok": False,
            "needs_playwright": True,
            "suggest_pending": job_type == "detect_selector",
            "error": (
                "このサイトはPlaywright環境が必要です。GITHUB_TOKEN / GITHUB_REPO 未設定のため、"
                "セレクタに `.__pending_ai_detect__` を入れて登録すれば次回GitHub Actions監視時に自動で修復されます。"
            ),
        })
    with closing(db.connect_db(monitor.DB_FILE)) as conn:
        db.prepare_db(conn)
        job_id = db.create_web_job(conn, job_type, url, selector)
        ok, err = _dispatch_github_workflow("web-job.yml", {"job_id": job_id})
        if not ok:
            db.update_web_job(conn, job_id, "error", {"ok": False, "error": err})
            return jsonify({"ok": False, "error": f"ジョブ起動に失敗しました: {err}"}), 502
    return jsonify({"ok": True, "queued": True, "job_id": job_id})


@app.route("/api/detect_selector", methods=["POST"])
def api_detect_selector():
    payload = request.get_json(silent=True) or {}
    url = (payload.get("url") or "").strip()
    if not url:
        return jsonify({"ok": False, "error": "URLが空です"}), 400
    try:
        result = monitor.detect_selector_with_gemini(url)
        if isinstance(result, dict) and result.get("needs_playwright"):
            return _queue_playwright_job("detect_selector", url)
        if isinstance(result, dict) and "items" in result:
            result = {k: v for k, v in result.items() if k != "items"}
        return jsonify(result)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/test_selector", methods=["POST"])
def api_test_selector():
    payload = request.get_json(silent=True) or {}
    url = (payload.get("url") or "").strip()
    selector = (payload.get("selector") or "").strip()
    if not url or not selector:
        return jsonify({"ok": False, "error": "URLとセレクタが必要です"}), 400
    try:
        result = monitor.test_fetch_site(url, selector)
        if isinstance(result, dict) and result.get("needs_playwright"):
            return _queue_playwright_job("test_selector", url, selector)
        return jsonify(result)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/job/<int:job_id>", methods=["GET"])
def api_job(job_id: int):
    with closing(db.connect_db(monitor.DB_FILE)) as conn:
        db.prepare_db(conn)
        job = db.get_web_job(conn, job_id)
    if not job:
        return jsonify({"ok": False, "error": "ジョブが見つかりません"}), 404
    return jsonify({"ok": True, "job": job})


# ---------------------------------------------------------------- 海外ニュース RSS 管理タブ
RSS_HTML = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>海外ニュースRSS管理（クラウド版）</title>
<style>
  :root {
    --bg: #f1f5f9;
    --card: #ffffff;
    --text: #0f172a;
    --muted: #64748b;
    --border: #e2e8f0;
    --primary: #2563eb;
    --primary-hover: #1d4ed8;
    --run: #059669;
    --test: #0f766e;
    --danger: #dc2626;
  }
  * { box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); margin: 0; padding: 16px; }
  .container { max-width: 1280px; margin: 0 auto; }
  .header { display: flex; flex-wrap: wrap; gap: 12px; justify-content: space-between; align-items: center; margin-bottom: 14px; }
  .header h1 { font-size: 20px; margin: 0; }
  .header-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .nav-tabs { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 14px; }
  .nav-tab { padding: 8px 14px; border-radius: 8px; font-size: 13px; font-weight: 600; text-decoration: none; background: #fff; color: #334155; border: 1px solid var(--border); }
  .nav-tab.active { background: var(--primary); color: #fff; border-color: var(--primary); }
  .status-pills { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; }
  .pill { font-size: 12px; font-weight: 600; padding: 5px 10px; border-radius: 999px; background: #fff; border: 1px solid var(--border); color: #334155; }
  .pill-ok { background: #ecfdf5; border-color: #a7f3d0; color: #065f46; }
  .pill-warn { background: #fffbeb; border-color: #fde68a; color: #92400e; }
  .panel { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; margin-bottom: 18px; box-shadow: 0 1px 3px rgba(0,0,0,0.04); }
  .panel h2 { font-size: 15px; margin: 0 0 12px; }
  label { display: block; font-size: 12px; font-weight: 600; color: #475569; margin-bottom: 4px; }
  input[type="text"], input[type="url"], textarea, select {
    width: 100%; padding: 9px 11px; border: 1px solid #cbd5e1; border-radius: 7px; font-size: 14px; background: #fff; font-family: inherit;
  }
  textarea { min-height: 68px; resize: vertical; }
  .form-grid { display: grid; grid-template-columns: repeat(12, 1fr); gap: 10px; margin-bottom: 10px; }
  .col-6 { grid-column: span 6; }
  .col-4 { grid-column: span 4; }
  .col-3 { grid-column: span 3; }
  .col-2 { grid-column: span 2; }
  .col-12 { grid-column: span 12; }
  button, .btn {
    border: none; border-radius: 7px; padding: 9px 13px; font-size: 13px; font-weight: 600; cursor: pointer;
    background: var(--primary); color: #fff; text-decoration: none; display: inline-flex; align-items: center; justify-content: center; gap: 5px; white-space: nowrap;
  }
  button:disabled { opacity: 0.6; cursor: wait; }
  .btn-run { background: var(--run); }
  .btn-test { background: var(--test); }
  .btn-outline { background: #fff; color: #334155; border: 1px solid #cbd5e1; }
  .btn-danger { background: var(--danger); padding: 6px 10px; font-size: 12px; }
  .btn-sm { padding: 6px 9px; font-size: 12px; }
  .status-box { margin-bottom: 14px; padding: 10px 12px; border-radius: 8px; font-size: 13px; display: none; white-space: pre-line; }
  .status-ok { background: #ecfdf5; border: 1px solid #a7f3d0; color: #065f46; }
  .status-err { background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; }
  .status-info { background: #eff6ff; border: 1px solid #bfdbfe; color: #1e40af; }
  .table-wrap { overflow-x: auto; -webkit-overflow-scrolling: touch; }
  table { width: 100%; border-collapse: collapse; min-width: 780px; font-size: 13px; }
  th, td { padding: 10px 8px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: middle; }
  th { background: #f8fafc; color: #475569; font-weight: 600; font-size: 12px; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
  .b-on { background: #dcfce7; color: #166534; }
  .b-off { background: #f1f5f9; color: #64748b; }
  .b-kw { background: #ede9fe; color: #5b21b6; }
  .b-all { background: #fef3c7; color: #92400e; }
  .b-next { background: #dbeafe; color: #1e40af; }
  .b-err { background: #fee2e2; color: #b91c1c; }
  .actions { display: flex; gap: 6px; justify-content: flex-end; flex-wrap: nowrap; }
  .muted { font-size: 12px; color: var(--muted); }
  @media (max-width: 768px) {
    body { padding: 10px; }
    .panel { padding: 14px; }
    .col-6, .col-4, .col-3, .col-2 { grid-column: span 12; }
    .header h1 { font-size: 17px; }
  }
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <h1>📰 海外ニュースRSS管理（クラウド版）</h1>
    <div class="header-actions">
      <button type="button" id="btn_rss_test" class="btn-test" onclick="rssAction('/api/rss/test_notify', 'btn_rss_test', 'テスト通知を送信中...')">📨 テスト通知送信</button>
      <button type="button" id="btn_rss_run" class="btn-run" onclick="rssAction('/api/rss/run_now', 'btn_rss_run', 'RSS即時チェックを起動中...')">▶️ 今すぐRSSチェック</button>
      {% if auth_enabled %}
        <a href="{{ url_for('logout') }}" class="btn btn-outline btn-sm">ログアウト</a>
      {% endif %}
    </div>
  </div>

  <div class="nav-tabs">
    <a href="{{ url_for('index') }}" class="nav-tab">🛒 ECサイト監視</a>
    <a href="{{ url_for('rss_index') }}" class="nav-tab active">📰 海外ニュースRSS</a>
  </div>

  <div class="status-pills">
    <span class="pill {{ 'pill-ok' if db_mode == 'postgres' else 'pill-warn' }}">
      🗄️ DB: {{ 'Supabase PostgreSQL' if db_mode == 'postgres' else 'SQLite (ローカル)' }}
    </span>
    <span class="pill {{ 'pill-ok' if has_rss_webhook else 'pill-warn' }}">
      🔔 Webhook: {{ '設定済み' if has_rss_webhook else '未設定（DISCORD_RSS_WEBHOOK_URL）' }}
    </span>
    <span class="pill {{ 'pill-ok' if has_actions else 'pill-warn' }}">
      ⚙️ GitHub Actions: {{ '連携済み' if has_actions else '未設定（GITHUB_TOKEN/REPO）' }}
    </span>
    <span class="pill">📚 既読累計: {{ seen_total }}件</span>
  </div>
  <div id="rss_status" class="status-box"></div>

  <div class="panel">
    <h2>🔑 キーワードフィルタ設定（カンマ区切り・大文字小文字無視）</h2>
    <form method="post" action="{{ url_for('rss_save_settings') }}">
      <div class="form-grid">
        <div class="col-6">
          <label>通知対象キーワード (include_keywords)</label>
          <textarea name="include_keywords" placeholder="Nike, Jordan, ASICS, New Balance, Supreme">{{ include_kws_str }}</textarea>
        </div>
        <div class="col-6">
          <label>除外ノイズキーワード (exclude_keywords) ※GS等の3文字以下は単語境界で誤爆防止</label>
          <textarea name="exclude_keywords" placeholder="WMNS, GS, Kids">{{ exclude_kws_str }}</textarea>
        </div>
      </div>
      <button type="submit">💾 キーワードを保存</button>
    </form>
  </div>

  <div class="panel">
    <h2>📡 監視対象メディア ({{ feeds|length }}件)</h2>
    <div class="table-wrap" style="margin-bottom:16px;">
      <table>
        <thead>
          <tr>
            <th>状態</th>
            <th>メディア名 / URL</th>
            <th>方式</th>
            <th>通知モード</th>
            <th>最終チェック (JST)</th>
            <th style="text-align:right;">操作</th>
          </tr>
        </thead>
        <tbody>
          {% for f in feeds %}
          <tr>
            <td>
              {% if f.enabled %}<span class="badge b-on">ON</span>{% else %}<span class="badge b-off">OFF</span>{% endif %}
            </td>
            <td>
              <div style="font-weight:600;">{{ f.name }}</div>
              <a class="muted" href="{{ f.url }}" target="_blank" rel="noopener noreferrer">{{ f.url }}</a>
              {% if f.last_error %}<div><span class="badge b-err" title="{{ f.last_error }}">エラー</span></div>{% endif %}
            </td>
            <td>
              {% if f.source_type == 'houseofheat_next' %}
                <span class="badge b-next">__NEXT_DATA__</span>
              {% else %}
                <span class="badge b-off">RSS</span>
              {% endif %}
            </td>
            <td>
              {% if f.filter_mode == 'all' %}
                <span class="badge b-all">全件通知</span>
              {% else %}
                <span class="badge b-kw">キーワード一致</span>
              {% endif %}
            </td>
            <td>{{ f.last_checked_str }}</td>
            <td>
              <div class="actions">
                <form method="post" action="{{ url_for('rss_toggle_feed', feed_id=f.id) }}" style="margin:0;">
                  <button type="submit" class="btn-outline btn-sm">{{ 'OFFにする' if f.enabled else 'ONにする' }}</button>
                </form>
                <form method="post" action="{{ url_for('rss_toggle_mode', feed_id=f.id) }}" style="margin:0;">
                  <button type="submit" class="btn-outline btn-sm">{{ 'KW一致へ' if f.filter_mode == 'all' else '全件へ' }}</button>
                </form>
                <form method="post" action="{{ url_for('rss_delete_feed', feed_id=f.id) }}" style="margin:0;" onsubmit="return confirm('「{{ f.name }}」を削除しますか？');">
                  <button type="submit" class="btn-danger">削除</button>
                </form>
              </div>
            </td>
          </tr>
          {% endfor %}
        </tbody>
      </table>
    </div>

    <h2 style="margin-top:8px;">➕ RSSメディアを追加</h2>
    <form method="post" action="{{ url_for('rss_add_feed') }}">
      <div class="form-grid">
        <div class="col-3"><input type="text" name="name" placeholder="メディア名" required></div>
        <div class="col-5" style="grid-column: span 5;"><input type="url" name="url" placeholder="https://example.com/feed/" required></div>
        <div class="col-2">
          <select name="filter_mode">
            <option value="keyword" selected>KW一致のみ</option>
            <option value="all">全件通知</option>
          </select>
        </div>
        <div class="col-2"><button type="submit" style="width:100%;">追加</button></div>
      </div>
    </form>
  </div>

  <div class="panel">
    <h2>🕒 最近の取得・通知履歴（最新30件）</h2>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>確認日時</th>
            <th>メディア</th>
            <th>タイトル（日本語訳 / 原文）</th>
            <th>一致KW</th>
          </tr>
        </thead>
        <tbody>
          {% for a in recent %}
          <tr>
            <td class="muted" style="white-space:nowrap;">{{ a.seen_at }}</td>
            <td style="white-space:nowrap; font-weight:600;">{{ a.feed_name }}</td>
            <td>
              <a href="{{ a.url }}" target="_blank" rel="noopener noreferrer" style="color:#0f172a; font-weight:600; text-decoration:none;">
                {{ a.title_ja or a.title }}
              </a>
              {% if a.title_ja and a.title_ja != a.title %}
                <div class="muted">{{ a.title }}</div>
              {% endif %}
            </td>
            <td class="muted">{{ a.matched_keywords or '—' }}</td>
          </tr>
          {% else %}
          <tr><td colspan="4" class="muted">まだ履歴がありません。</td></tr>
          {% endfor %}
        </tbody>
      </table>
    </div>
  </div>
</div>

<script>
function setRssStatus(kind, msg) {
  const el = document.getElementById('rss_status');
  el.style.display = 'block';
  el.className = 'status-box ' + (kind === 'ok' ? 'status-ok' : kind === 'err' ? 'status-err' : 'status-info');
  el.textContent = msg;
}
async function rssAction(endpoint, btnId, loadingMsg) {
  const btn = document.getElementById(btnId);
  btn.disabled = true;
  setRssStatus('info', '⏳ ' + loadingMsg);
  try {
    const resp = await fetch(endpoint, {method: 'POST'});
    const data = await resp.json();
    if (data.ok) {
      setRssStatus('ok', '✅ ' + (data.message || '完了しました'));
    } else {
      setRssStatus('err', '⚠️ ' + (data.error || '失敗しました'));
    }
  } catch (e) {
    setRssStatus('err', '❌ 通信エラー: ' + e);
  } finally {
    btn.disabled = false;
  }
}
</script>
</body>
</html>"""


def _load_rss_default_config() -> dict:
    from rss_monitor import monitor as rss_mon
    return rss_mon.load_config()


def _parse_kw_input(raw: str) -> list[str]:
    seen = set()
    out = []
    for part in (raw or "").replace("\n", ",").split(","):
        kw = part.strip()
        if kw and kw.lower() not in seen:
            seen.add(kw.lower())
            out.append(kw)
    return out


@app.route("/rss")
def rss_index():
    from rss_monitor import monitor as rss_mon
    with closing(db.connect_db(monitor.DB_FILE)) as conn:
        db.prepare_db(conn)
        try:
            db.seed_rss_from_config(conn, _load_rss_default_config())
        except Exception:
            pass
        feed_rows = conn.execute(
            """
            SELECT id, name, url, COALESCE(source_type, 'rss'), COALESCE(enabled, 1),
                   COALESCE(filter_mode, 'keyword'), COALESCE(color, 3447003),
                   COALESCE(last_checked, 0), COALESCE(last_error, '')
            FROM rss_feeds
            ORDER BY id ASC
            """
        ).fetchall()
        feeds = [
            {
                "id": r[0],
                "name": r[1],
                "url": r[2],
                "source_type": r[3],
                "enabled": bool(r[4]),
                "filter_mode": r[5],
                "color": r[6],
                "last_checked_str": format_ts_jst(r[7]),
                "last_error": r[8],
            }
            for r in feed_rows
        ]
        include_kws = db.get_rss_setting(conn, "include_keywords", []) or []
        exclude_kws = db.get_rss_setting(conn, "exclude_keywords", []) or []
        seen_total = conn.execute("SELECT COUNT(*) FROM rss_seen_articles").fetchone()[0]
        recent_rows = conn.execute(
            """
            SELECT feed_name, title, COALESCE(title_ja, ''), url,
                   COALESCE(matched_keywords, ''), COALESCE(seen_at, '')
            FROM rss_seen_articles
            ORDER BY seen_at DESC
            LIMIT 30
            """
        ).fetchall()
        recent = [
            {
                "feed_name": r[0],
                "title": r[1],
                "title_ja": r[2],
                "url": r[3],
                "matched_keywords": r[4],
                "seen_at": r[5],
            }
            for r in recent_rows
        ]

    return render_template_string(
        RSS_HTML,
        feeds=feeds,
        include_kws_str=", ".join(include_kws),
        exclude_kws_str=", ".join(exclude_kws),
        seen_total=int(seen_total or 0),
        recent=recent,
        db_mode="postgres" if db.is_postgres() else "sqlite",
        has_rss_webhook=bool(rss_mon.get_webhook_url()),
        has_actions=_has_github_actions(),
        auth_enabled=bool(_get_admin_password()),
    )


@app.route("/rss/settings", methods=["POST"])
def rss_save_settings():
    include_kws = _parse_kw_input(request.form.get("include_keywords", ""))
    exclude_kws = _parse_kw_input(request.form.get("exclude_keywords", ""))
    with closing(db.connect_db(monitor.DB_FILE)) as conn:
        db.prepare_db(conn)
        db.set_rss_setting(conn, "include_keywords", include_kws)
        db.set_rss_setting(conn, "exclude_keywords", exclude_kws)
    return redirect(url_for("rss_index"))


@app.route("/rss/feed/add", methods=["POST"])
def rss_add_feed():
    name = (request.form.get("name") or "").strip()
    url = (request.form.get("url") or "").strip()
    filter_mode = (request.form.get("filter_mode") or "keyword").strip()
    if name and url.startswith(("http://", "https://")):
        with closing(db.connect_db(monitor.DB_FILE)) as conn:
            db.prepare_db(conn)
            try:
                conn.execute(
                    """
                    INSERT INTO rss_feeds (name, url, source_type, enabled, filter_mode, color, last_checked, last_error)
                    VALUES (?, ?, 'rss', 1, ?, 3447003, 0, '')
                    """,
                    (name, url, filter_mode if filter_mode in ("keyword", "all") else "keyword"),
                )
                conn.commit()
            except db.DBIntegrityError:
                conn.rollback()
    return redirect(url_for("rss_index"))


@app.route("/rss/feed/<int:feed_id>/toggle", methods=["POST"])
def rss_toggle_feed(feed_id: int):
    with closing(db.connect_db(monitor.DB_FILE)) as conn:
        db.prepare_db(conn)
        row = conn.execute("SELECT COALESCE(enabled, 1) FROM rss_feeds WHERE id = ?", (feed_id,)).fetchone()
        if row is not None:
            new_val = 0 if int(row[0]) else 1
            conn.execute("UPDATE rss_feeds SET enabled = ? WHERE id = ?", (new_val, feed_id))
            conn.commit()
    return redirect(url_for("rss_index"))


@app.route("/rss/feed/<int:feed_id>/mode", methods=["POST"])
def rss_toggle_mode(feed_id: int):
    with closing(db.connect_db(monitor.DB_FILE)) as conn:
        db.prepare_db(conn)
        row = conn.execute("SELECT COALESCE(filter_mode, 'keyword') FROM rss_feeds WHERE id = ?", (feed_id,)).fetchone()
        if row is not None:
            new_mode = "keyword" if row[0] == "all" else "all"
            conn.execute("UPDATE rss_feeds SET filter_mode = ? WHERE id = ?", (new_mode, feed_id))
            conn.commit()
    return redirect(url_for("rss_index"))


@app.route("/rss/feed/<int:feed_id>/delete", methods=["POST"])
def rss_delete_feed(feed_id: int):
    with closing(db.connect_db(monitor.DB_FILE)) as conn:
        db.prepare_db(conn)
        conn.execute("DELETE FROM rss_feeds WHERE id = ?", (feed_id,))
        conn.commit()
    return redirect(url_for("rss_index"))


@app.route("/api/rss/run_now", methods=["POST"])
def api_rss_run_now():
    if not _has_github_actions():
        return jsonify({
            "ok": False,
            "error": "GITHUB_TOKEN と GITHUB_REPO をVercelの環境変数に設定すると手動実行できます。",
        }), 400
    ok, err = _dispatch_github_workflow("rss-news.yml", {"mode": "once"})
    if not ok:
        return jsonify({"ok": False, "error": err}), 502
    return jsonify({
        "ok": True,
        "message": "GitHub Actions で RSS ニュースチェックを開始しました（約30秒で完了します）。",
    })


@app.route("/api/rss/test_notify", methods=["POST"])
def api_rss_test_notify():
    from rss_monitor import monitor as rss_mon
    webhook_url = rss_mon.get_webhook_url()
    if not webhook_url:
        return jsonify({
            "ok": False,
            "error": "DISCORD_RSS_WEBHOOK_URL が未設定です（Vercel の Environment Variables に追加してください）。",
        }), 400
    try:
        rc = rss_mon.run_test_notification()
        if rc == 0:
            return jsonify({"ok": True, "message": "Discord へテスト通知を1件送信しました。"})
        return jsonify({"ok": False, "error": "テスト通知の送信に失敗しました。"}), 502
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


if __name__ == "__main__":
    app.run(debug=True, port=5000)
