from contextlib import closing
from datetime import datetime
import sqlite3
from flask import Flask, jsonify, redirect, render_template_string, request, url_for

import monitor

app = Flask(__name__)
DB_FILE = monitor.DB_FILE


def format_ts(ts) -> str:
    if not ts:
        return "未実行"
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%m/%d %H:%M")
    except Exception:
        return "不明"


HTML_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="ja">
<head>
    <meta charset="UTF-8">
    <title>監視サイト管理（AI自動判定・Shopify・せどり対応）</title>
    <style>
        body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background-color: #f8f9fa; color: #333; margin: 0; padding: 28px; }
        .container { max-width: 1280px; margin: 0 auto; background: #fff; padding: 28px; border-radius: 8px; box-shadow: 0 1px 4px rgba(0,0,0,0.08); }
        h1 { font-size: 20px; color: #1e293b; margin-top: 0; margin-bottom: 20px; }
        h3 { font-size: 16px; color: #334155; margin-top: 0; }
        .add-box { background: #f8fafc; border: 1px solid #e2e8f0; padding: 20px; border-radius: 6px; margin-bottom: 28px; }
        .form-row { display: flex; gap: 10px; margin-bottom: 10px; flex-wrap: wrap; align-items: center; }
        input[type="text"], input[type="url"], input[type="number"], select {
            padding: 8px 12px; border: 1px solid #cbd5e1; border-radius: 4px; font-size: 13px; box-sizing: border-box;
        }
        input:focus, select:focus { outline: none; border-color: #3b82f6; box-shadow: 0 0 0 2px rgba(59,130,246,0.15); }
        details.adv-box { margin-top: 8px; margin-bottom: 10px; background: #fff; border: 1px solid #e2e8f0; border-radius: 6px; padding: 10px 14px; }
        details.adv-box summary { cursor: pointer; font-size: 13px; font-weight: 600; color: #475569; user-select: none; }
        .adv-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 10px; margin-top: 12px; }
        .adv-field label { display: block; font-size: 12px; color: #475569; margin-bottom: 4px; font-weight: 500; }
        .adv-field input[type="text"], .adv-field input[type="url"] { width: 100%; }
        .chk-row { display: flex; gap: 18px; flex-wrap: wrap; margin-top: 10px; font-size: 13px; color: #334155; }
        .chk-row label { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
        button, .btn {
            background-color: #2563eb; color: white; border: none; padding: 8px 14px;
            cursor: pointer; border-radius: 4px; font-size: 13px; text-decoration: none; display: inline-block; font-weight: 500;
        }
        button:hover, .btn:hover { background-color: #1d4ed8; }
        button:disabled { opacity: 0.6; cursor: wait; }
        .btn-ai { background-color: #7c3aed; }
        .btn-ai:hover { background-color: #6d28d9; }
        .btn-test { background-color: #0f766e; }
        .btn-test:hover { background-color: #115e59; }
        .btn-delete { background-color: #dc2626; padding: 6px 10px; font-size: 12px; }
        .btn-delete:hover { background-color: #b91c1c; }
        .btn-edit { background-color: #475569; padding: 6px 10px; font-size: 12px; margin-right: 4px; }
        .btn-edit:hover { background-color: #334155; }
        .status-box { margin-top: 8px; padding: 10px 12px; border-radius: 4px; font-size: 13px; display: none; white-space: pre-line; }
        .status-ok { background: #ecfdf5; border: 1px solid #a7f3d0; color: #065f46; }
        .status-err { background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; }
        .status-info { background: #eff6ff; border: 1px solid #bfdbfe; color: #1e40af; }
        table { width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 13px; table-layout: fixed; }
        th, td { padding: 10px 7px; text-align: left; border-bottom: 1px solid #e2e8f0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        th { background-color: #f1f5f9; font-weight: 600; color: #475569; }
        code { background: #f1f5f9; padding: 2px 6px; border-radius: 4px; font-size: 12px; color: #be123c; }
        .badge { display: inline-block; padding: 2px 6px; border-radius: 999px; font-size: 11px; font-weight: 600; margin-right: 2px; }
        .badge-shopify { background: #dcfce7; color: #166534; }
        .badge-acrnm { background: #dbeafe; color: #1e40af; }
        .badge-css { background: #e0e7ff; color: #3730a3; }
        .badge-any { background: #fef3c7; color: #92400e; }
        .badge-opt { background: #f1f5f9; color: #334155; }
        .badge-kw { background: #ede9fe; color: #5b21b6; }
        .badge-wh { background: #cffafe; color: #155e75; }
        .badge-fail { background: #fee2e2; color: #b91c1c; }
        .action-cell { white-space: nowrap; text-align: right; }
    </style>
</head>
<body>
    <div class="container">
        <h1>🔍 監視サイト管理（新商品・再入荷・値下げ / Shopify JSON / Gemini AI判定）</h1>

        <div class="add-box">
            <h3>新規追加</h3>
            <form action="{{ url_for('add_site') }}" method="post">
                <div class="form-row">
                    <input type="text" name="site_name" placeholder="サイト名 (例: NUBIAN NEW)" style="flex: 2;" required>
                    <input type="url" id="add_url" name="url" placeholder="https://..." style="flex: 3;" required>
                    <button type="button" id="btn_ai_add" class="btn-ai" onclick="detectSelector('add_url', 'add_selector', 'add_status', 'btn_ai_add')">🤖 AIで自動判定</button>
                </div>
                <div class="form-row">
                    <input type="text" id="add_selector" name="selector" placeholder="CSSセレクタ / __SHOPIFY_JSON__ / __ACRNM_PRODUCT__" style="flex: 3;" required>
                    <select name="mode" style="flex: 1.3;">
                        <option value="new_only" selected>新商品＋再入荷/値下げ</option>
                        <option value="any_change">全変更通知(単一商品向け)</option>
                    </select>
                    <input type="number" name="timeout_ms" placeholder="タイムアウト(ms)" value="10000" style="flex: 0.7;" required>
                    <input type="number" name="interval_sec" placeholder="間隔(秒)" value="600" style="flex: 0.7;" required>
                    <button type="button" class="btn-test" onclick="testSelector('add_url', 'add_selector', 'add_status')">🧪 テスト</button>
                    <button type="submit">登録</button>
                </div>

                <details class="adv-box">
                    <summary>⚙️ せどり向け詳細オプション（キーワード絞込・再入荷通知・専用Webhook）</summary>
                    <div class="adv-grid">
                        <div class="adv-field">
                            <label>必須キーワード（カンマ区切り・空なら全件）</label>
                            <input type="text" name="filter_keywords" placeholder="例: nike, supreme, 限定">
                        </div>
                        <div class="adv-field">
                            <label>優先通知キーワード（@here付き等で即通知）</label>
                            <input type="text" name="priority_keywords" placeholder="例: travis, dunk, box logo">
                        </div>
                        <div class="adv-field">
                            <label>除外キーワード（ブラックリスト）</label>
                            <input type="text" name="exclude_keywords" placeholder="例: ステッカー, ソックス, kids">
                        </div>
                        <div class="adv-field">
                            <label>サイト別 Webhook URL（空なら環境変数を使用）</label>
                            <input type="url" name="webhook_url" placeholder="https://discord.com/api/webhooks/...">
                        </div>
                        <div class="adv-field">
                            <label>優先通知用 Webhook URL（空なら環境変数/通常先）</label>
                            <input type="url" name="priority_webhook_url" placeholder="https://discord.com/api/webhooks/...">
                        </div>
                    </div>
                    <div class="chk-row">
                        <label><input type="checkbox" name="notify_restock" value="1" checked> 再入荷・値下げ(5%以上)も通知</label>
                        <label><input type="checkbox" name="notify_sold_out_new" value="1"> 初回から売り切れの新商品も通知</label>
                    </div>
                </details>
            </form>
            <div id="add_status" class="status-box"></div>
        </div>

        <h3 style="margin-bottom: 8px;">登録リスト ({{ sites|length }}件)</h3>
        <table>
            <tr>
                <th style="width: 4%;">ID</th>
                <th style="width: 15%;">サイト名</th>
                <th style="width: 5%;">URL</th>
                <th style="width: 14%;">方式 / オプション</th>
                <th style="width: 19%;">セレクタ</th>
                <th style="width: 7%;">既出</th>
                <th style="width: 7%;">間隔</th>
                <th style="width: 11%;">最終チェック</th>
                <th style="width: 6%;">状態</th>
                <th style="width: 12%; text-align: right;">操作</th>
            </tr>
            {% for s in sites %}
            <tr>
                <td>{{ s[0] }}</td>
                <td title="{{ s[1] }}">{{ s[1] }}</td>
                <td><a href="{{ s[2] }}" target="_blank" style="color: #2563eb; text-decoration: none;">開く</a></td>
                <td>
                    {% if s[3] == '__SHOPIFY_JSON__' %}
                        <span class="badge badge-shopify">Shopify</span>
                    {% elif s[3] == '__ACRNM_PRODUCT__' %}
                        <span class="badge badge-acrnm">ACRONYM</span>
                    {% else %}
                        <span class="badge badge-css">CSS</span>
                    {% endif %}
                    {% if s[6] == 'any_change' %}
                        <span class="badge badge-any">全変更</span>
                    {% elif s[10] %}
                        <span class="badge badge-opt">再入荷ON</span>
                    {% endif %}
                    {% if s[11] %}
                        <span class="badge badge-kw">KW</span>
                    {% endif %}
                    {% if s[12] %}
                        <span class="badge badge-wh">専用WH</span>
                    {% endif %}
                </td>
                <td title="{{ s[3] }}"><code>{{ s[3] }}</code></td>
                <td>{{ s[7] }}件</td>
                <td>{{ s[5] }}秒</td>
                <td title="{{ s[8] }}">{{ s[8] }}</td>
                <td>
                    {% if s[9] > 0 %}
                        <span class="badge badge-fail">失敗{{ s[9] }}</span>
                    {% else %}
                        <span style="color: #16a34a; font-size: 12px;">正常</span>
                    {% endif %}
                </td>
                <td class="action-cell">
                    <a href="{{ url_for('edit_site', id=s[0]) }}" class="btn btn-edit">編集</a>
                    <form action="{{ url_for('delete_site', id=s[0]) }}" method="post" style="display:inline;" onsubmit="return confirm('削除しますか？');">
                        <button type="submit" class="btn-delete">削除</button>
                    </form>
                </td>
            </tr>
            {% else %}
            <tr><td colspan="10" style="text-align: center; color: #64748b; padding: 20px;">登録されているサイトはありません</td></tr>
            {% endfor %}
        </table>
    </div>

    <script>
    async function detectSelector(urlId, selId, statusId, btnId) {
        const url = document.getElementById(urlId).value.trim();
        const statusEl = document.getElementById(statusId);
        const btn = document.getElementById(btnId);
        if (!url) { alert('先にURLを入力してください'); return; }

        btn.disabled = true;
        statusEl.className = 'status-box status-info';
        statusEl.style.display = 'block';
        statusEl.textContent = '⏳ ページを解析中...（Shopify JSONチェック → Gemini AI判定。10〜20秒ほどかかります）';

        try {
            const res = await fetch('/api/detect_selector', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ url })
            });
            const data = await res.json();
            if (data.ok) {
                document.getElementById(selId).value = data.selector;
                statusEl.className = 'status-box status-ok';
                statusEl.textContent =
                    `✅ 判定成功（${data.count}件検出）: ${data.selector}\n` +
                    `理由: ${data.reason}\n` +
                    `サンプル:\n・${(data.samples || []).join('\n・')}`;
            } else {
                if (data.selector) document.getElementById(selId).value = data.selector;
                statusEl.className = 'status-box status-err';
                statusEl.textContent = `❌ 判定失敗: ${data.error || '不明なエラー'}`;
            }
        } catch (e) {
            statusEl.className = 'status-box status-err';
            statusEl.textContent = `❌ 通信エラー: ${e}`;
        } finally {
            btn.disabled = false;
        }
    }

    async function testSelector(urlId, selId, statusId) {
        const url = document.getElementById(urlId).value.trim();
        const selector = document.getElementById(selId).value.trim();
        const statusEl = document.getElementById(statusId);
        if (!url || !selector) { alert('URLとセレクタを入力してください'); return; }

        statusEl.className = 'status-box status-info';
        statusEl.style.display = 'block';
        statusEl.textContent = '⏳ 取得テストを実行中...';

        try {
            const res = await fetch('/api/test_selector', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ url, selector })
            });
            const data = await res.json();
            if (data.ok) {
                statusEl.className = 'status-box status-ok';
                statusEl.textContent =
                    `✅ テスト成功（${data.count}件検出）\nサンプル:\n・${(data.samples || []).join('\n・')}`;
            } else {
                statusEl.className = 'status-box status-err';
                statusEl.textContent = `❌ テスト失敗: ${data.error}`;
            }
        } catch (e) {
            statusEl.className = 'status-box status-err';
            statusEl.textContent = `❌ 通信エラー: ${e}`;
        }
    }
    </script>
</body>
</html>
"""

EDIT_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="ja">
<head>
    <meta charset="UTF-8">
    <title>サイト情報の編集</title>
    <style>
        body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background-color: #f8f9fa; color: #333; margin: 0; padding: 36px; }
        .container { max-width: 680px; margin: 0 auto; background: #fff; padding: 30px; border-radius: 8px; box-shadow: 0 1px 4px rgba(0,0,0,0.08); }
        h2 { font-size: 18px; color: #1e293b; margin-top: 0; margin-bottom: 20px; }
        .form-group { margin-bottom: 14px; }
        label { display: block; font-weight: 500; font-size: 13px; color: #475569; margin-bottom: 5px; }
        input[type="text"], input[type="url"], input[type="number"], select {
            width: 100%; padding: 8px 12px; border: 1px solid #cbd5e1; border-radius: 4px; font-size: 14px; box-sizing: border-box;
        }
        .inline-row { display: flex; gap: 8px; }
        .two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
        .section-box { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 14px; margin-top: 16px; margin-bottom: 16px; }
        .section-title { font-size: 13px; font-weight: 600; color: #334155; margin-bottom: 10px; }
        .chk-row { display: flex; gap: 16px; flex-wrap: wrap; margin-top: 6px; font-size: 13px; color: #334155; }
        .chk-row label { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; margin-bottom: 0; font-weight: 400; }
        button, .btn-cancel {
            padding: 8px 14px; border-radius: 4px; font-size: 13px; text-decoration: none;
            border: none; cursor: pointer; display: inline-block; font-weight: 500;
        }
        .btn-save { background-color: #059669; color: white; }
        .btn-ai { background-color: #7c3aed; color: white; white-space: nowrap; }
        .btn-test { background-color: #0f766e; color: white; white-space: nowrap; }
        .btn-cancel { background-color: #e2e8f0; color: #334155; margin-left: 8px; }
        .status-box { margin-top: 10px; padding: 10px 12px; border-radius: 4px; font-size: 13px; display: none; white-space: pre-line; }
        .status-ok { background: #ecfdf5; border: 1px solid #a7f3d0; color: #065f46; }
        .status-err { background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; }
        .status-info { background: #eff6ff; border: 1px solid #bfdbfe; color: #1e40af; }
        .note { font-size: 12px; color: #64748b; margin-top: 4px; }
    </style>
</head>
<body>
    <div class="container">
        <h2>✏️ 編集 (ID: {{ site[0] }})</h2>
        <form action="{{ url_for('edit_site', id=site[0]) }}" method="post">
            <div class="form-group">
                <label>サイト名・アイテム名</label>
                <input type="text" name="site_name" value="{{ site[1] }}" required>
            </div>
            <div class="form-group">
                <label>URL</label>
                <div class="inline-row">
                    <input type="url" id="edit_url" name="url" value="{{ site[2] }}" required>
                    <button type="button" id="btn_ai_edit" class="btn-ai" onclick="detectSelector()">🤖 AI判定</button>
                </div>
            </div>
            <div class="form-group">
                <label>CSSセレクタ（Shopifyは <code>__SHOPIFY_JSON__</code> / ACRONYM単体は <code>__ACRNM_PRODUCT__</code>）</label>
                <div class="inline-row">
                    <input type="text" id="edit_selector" name="selector" value="{{ site[3] }}" required>
                    <button type="button" class="btn-test" onclick="testSelector()">🧪 テスト</button>
                </div>
                <div class="note">※URLまたはセレクタを変更して保存すると、既出履歴・キャッシュがリセットされ次回巡回時に基準再登録されます。</div>
                <div id="edit_status" class="status-box"></div>
            </div>
            <div class="two-col">
                <div class="form-group">
                    <label>通知モード</label>
                    <select name="mode">
                        <option value="new_only" {% if site[6] != 'any_change' %}selected{% endif %}>新商品＋再入荷/値下げ（推奨）</option>
                        <option value="any_change" {% if site[6] == 'any_change' %}selected{% endif %}>全変更通知（単一商品の在庫・価格監視向け）</option>
                    </select>
                </div>
                <div class="two-col">
                    <div class="form-group">
                        <label>タイムアウト (ms)</label>
                        <input type="number" name="timeout_ms" value="{{ site[4] }}" required>
                    </div>
                    <div class="form-group">
                        <label>監視間隔 (秒)</label>
                        <input type="number" name="interval_sec" value="{{ site[5] }}" required>
                    </div>
                </div>
            </div>

            <div class="section-box">
                <div class="section-title">⚙️ せどり向け詳細オプション</div>
                <div class="form-group">
                    <label>必須キーワード（カンマ区切り・空なら全件対象）</label>
                    <input type="text" name="filter_keywords" value="{{ site[7] }}" placeholder="例: nike, supreme, 限定">
                </div>
                <div class="form-group">
                    <label>優先通知キーワード（一致時に@here付き等で通知）</label>
                    <input type="text" name="priority_keywords" value="{{ site[8] }}" placeholder="例: travis, dunk, box logo">
                </div>
                <div class="form-group">
                    <label>除外キーワード（ブラックリスト）</label>
                    <input type="text" name="exclude_keywords" value="{{ site[9] }}" placeholder="例: ステッカー, ソックス, kids">
                </div>
                <div class="form-group">
                    <label>サイト別 Webhook URL（空なら環境変数を使用）</label>
                    <input type="url" name="webhook_url" value="{{ site[12] }}" placeholder="https://discord.com/api/webhooks/...">
                </div>
                <div class="form-group">
                    <label>優先通知用 Webhook URL（空なら環境変数/通常先）</label>
                    <input type="url" name="priority_webhook_url" value="{{ site[13] }}" placeholder="https://discord.com/api/webhooks/...">
                </div>
                <div class="chk-row">
                    <label><input type="checkbox" name="notify_restock" value="1" {% if site[10] %}checked{% endif %}> 再入荷・値下げ(5%以上)も通知</label>
                    <label><input type="checkbox" name="notify_sold_out_new" value="1" {% if site[11] %}checked{% endif %}> 初回から売り切れの新商品も通知</label>
                </div>
            </div>

            <div style="margin-top: 20px;">
                <button type="submit" class="btn-save">保存</button>
                <a href="{{ url_for('index') }}" class="btn-cancel">キャンセル</a>
            </div>
        </form>
    </div>

    <script>
    async function detectSelector() {
        const url = document.getElementById('edit_url').value.trim();
        const statusEl = document.getElementById('edit_status');
        const btn = document.getElementById('btn_ai_edit');
        btn.disabled = true;
        statusEl.className = 'status-box status-info';
        statusEl.style.display = 'block';
        statusEl.textContent = '⏳ ページを解析中...（10〜20秒ほどかかります）';
        try {
            const res = await fetch('/api/detect_selector', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ url })
            });
            const data = await res.json();
            if (data.ok) {
                document.getElementById('edit_selector').value = data.selector;
                statusEl.className = 'status-box status-ok';
                statusEl.textContent =
                    `✅ 判定成功（${data.count}件検出）: ${data.selector}\n理由: ${data.reason}\nサンプル:\n・${(data.samples || []).join('\n・')}`;
            } else {
                statusEl.className = 'status-box status-err';
                statusEl.textContent = `❌ 判定失敗: ${data.error}`;
            }
        } catch (e) {
            statusEl.className = 'status-box status-err';
            statusEl.textContent = `❌ 通信エラー: ${e}`;
        } finally {
            btn.disabled = false;
        }
    }

    async function testSelector() {
        const url = document.getElementById('edit_url').value.trim();
        const selector = document.getElementById('edit_selector').value.trim();
        const statusEl = document.getElementById('edit_status');
        statusEl.className = 'status-box status-info';
        statusEl.style.display = 'block';
        statusEl.textContent = '⏳ テスト中...';
        try {
            const res = await fetch('/api/test_selector', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ url, selector })
            });
            const data = await res.json();
            if (data.ok) {
                statusEl.className = 'status-box status-ok';
                statusEl.textContent = `✅ テスト成功（${data.count}件検出）\nサンプル:\n・${(data.samples || []).join('\n・')}`;
            } else {
                statusEl.className = 'status-box status-err';
                statusEl.textContent = `❌ テスト失敗: ${data.error}`;
            }
        } catch (e) {
            statusEl.className = 'status-box status-err';
            statusEl.textContent = `❌ 通信エラー: ${e}`;
        }
    }
    </script>
</body>
</html>
"""


def init_db():
    with closing(monitor.connect_db(DB_FILE)) as conn:
        monitor.prepare_db(conn)


@app.route("/")
def index():
    with closing(monitor.connect_db(DB_FILE)) as conn:
        monitor.prepare_db(conn)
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
                   COALESCE(s.priority_webhook_url, '')
            FROM sites s
            ORDER BY s.id DESC
            """
        ).fetchall()

        sites = []
        for r in rows:
            has_kw = bool((r[11] or "").strip() or (r[12] or "").strip() or (r[13] or "").strip())
            has_wh = bool((r[14] or "").strip() or (r[15] or "").strip())
            sites.append((
                r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7],
                format_ts(r[8]), r[9], r[10], has_kw, has_wh,
            ))
    return render_template_string(HTML_TEMPLATE, sites=sites)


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

    with closing(monitor.connect_db(DB_FILE)) as conn:
        monitor.prepare_db(conn)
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
        except sqlite3.IntegrityError:
            pass
    return redirect(url_for("index"))


@app.route("/edit/<int:id>", methods=["GET", "POST"])
def edit_site(id):
    with closing(monitor.connect_db(DB_FILE)) as conn:
        monitor.prepare_db(conn)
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

            prev = conn.execute("SELECT url, selector FROM sites WHERE id = ?", (id,)).fetchone()
            changed_target = prev and (prev[0] != url or prev[1] != selector)

            try:
                if changed_target:
                    # URLまたはセレクタ変更時は既出履歴とキャッシュをリセットし、次回を基準登録にする
                    conn.execute("DELETE FROM seen_items WHERE site_id = ?", (id,))
                    conn.execute(
                        """
                        UPDATE sites
                        SET site_name = ?, url = ?, selector = ?, timeout_ms = ?,
                            interval_sec = ?, mode = ?, last_value = NULL, fail_count = 0, last_checked = 0,
                            filter_keywords = ?, priority_keywords = ?, exclude_keywords = ?,
                            notify_restock = ?, notify_sold_out_new = ?,
                            webhook_url = ?, priority_webhook_url = ?,
                            etag = '', last_modified = ''
                        WHERE id = ?
                        """,
                        (
                            site_name, url, selector, timeout_ms, interval_sec, mode,
                            filter_keywords, priority_keywords, exclude_keywords,
                            notify_restock, notify_sold_out_new, webhook_url, priority_webhook_url,
                            id,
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
                            id,
                        ),
                    )
                conn.commit()
            except sqlite3.IntegrityError:
                pass
            return redirect(url_for("index"))

        site = conn.execute(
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
            (id,),
        ).fetchone()

    if not site:
        return redirect(url_for("index"))
    return render_template_string(EDIT_TEMPLATE, site=site)


@app.route("/delete/<int:id>", methods=["POST"])
def delete_site(id):
    with closing(monitor.connect_db(DB_FILE)) as conn:
        monitor.prepare_db(conn)
        conn.execute("DELETE FROM seen_items WHERE site_id = ?", (id,))
        conn.execute("DELETE FROM sites WHERE id = ?", (id,))
        conn.commit()
    return redirect(url_for("index"))


@app.route("/api/detect_selector", methods=["POST"])
def api_detect_selector():
    payload = request.get_json(silent=True) or {}
    url = (payload.get("url") or "").strip()
    if not url:
        return jsonify({"ok": False, "error": "URLが空です"}), 400
    try:
        result = monitor.detect_selector_with_gemini(url)
        # APIレスポンスに巨大なitems辞書は含めない
        if isinstance(result, dict) and "items" in result:
            result = {k: v for k, v in result.items() if k != "items"}
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/test_selector", methods=["POST"])
def api_test_selector():
    payload = request.get_json(silent=True) or {}
    url = (payload.get("url") or "").strip()
    selector = (payload.get("selector") or "").strip()
    if not url or not selector:
        return jsonify({"ok": False, "error": "URLとセレクタが必要です"}), 400
    result = monitor.test_fetch_site(url, selector)
    return jsonify(result)


if __name__ == "__main__":
    init_db()
    app.run(debug=True, port=5000)