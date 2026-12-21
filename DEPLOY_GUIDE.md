# ☁️ クラウド完結型・完全無料デプロイ手順書（GitHub + Vercel + Supabase）

この手順に沿うだけで、**クレカ登録なし・月額0円**のまま、PCの電源を切っても24時間動く監視システム＋スマホ対応の管理画面が完成します。

```
[スマホ / PC] ──► [Vercel 管理画面 (api/index.py)]
                        │
                        ├── サイトCRUD・状態確認 ──► [Supabase PostgreSQL]
                        │                               ▲
                        └── 「今すぐ監視」「AI判定」      │
                              ▼                         │
                     [GitHub Actions] ──────────────────┘
                       ├── fast-http.yml (5分おき / Shopify & ACRONYM)
                       ├── monitor.yml   (10分おき / 全サイト + Playwright)
                       └── web-job.yml   (VercelからのAI判定・テスト実行)
                              │
                              ▼
                        [Discord 通知]
```

---

## Step 1: Supabase 無料プロジェクト作成とテーブル準備

1. [Supabase](https://supabase.com/) に無料登録し、新規プロジェクトを作成します（Region は **Northeast Asia (Tokyo)** 推奨）。
2. 左メニューの **SQL Editor** を開き、`supabase/schema.sql` の内容をそのまま貼り付けて **Run** を実行します。
   - `sites` / `seen_items` / `web_jobs` テーブルが作成され、匿名APIアクセスを防ぐ RLS も自動で有効化されます。
3. 上部の **Connect** ボタン → **Connection string** → **Transaction pooler**（ポート **6543**）の URL をコピーします。
   - **重要**: GitHub Actions や Vercel から接続する際は、Direct connection（IPv6）ではなく **Transaction pooler（IPv4対応・ポート6543）** を使ってください。
   - 例: `postgresql://postgres.xxxxx:[YOUR-PASSWORD]@aws-0-ap-northeast-1.pooler.supabase.com:6543/postgres`

---

## Step 2: ローカルPCから既存データ（23サイト・4,841件）を移行

PowerShell で以下を実行します。

```powershell
cd C:\x_watcher
pip install "psycopg[binary]"

# 1. まずドライランでローカル件数を確認
python migrate_to_supabase.py --dry-run

# 2. Supabase の Transaction Pooler URL をセットして移行実行
$env:DATABASE_URL="postgresql://postgres.xxxxx:YOUR_PASSWORD@aws-0-ap-northeast-1.pooler.supabase.com:6543/postgres"
python migrate_to_supabase.py
```

最後に `MIGRATION_DONE` と表示され、SQLite と PostgreSQL の件数が一致すれば完了です（何度実行しても重複しない冪等設計です）。

---

## Step 3: GitHub リポジトリ作成 & GitHub Actions 設定

> **重要（無料枠の選び方）**
> - **Public リポジトリ（コードのみ公開）**: GitHub Actions の実行時間が **完全無料・無制限**。10分おき（＋高速HTTP 5分おき）でも0円です。監視URLやWebhook・APIキーはすべて Supabase / Secrets に保存され、`.gitignore` により DB・プロファイル等は一切アップロードされません。
> - **Private リポジトリ**: 無料枠は月 2,000分。`monitor.yml` の `cron` を `'*/30 * * * *'`〜`'*/45 * * * *'`、`fast-http.yml` を `'*/15 * * * *'` 程度に緩めれば無料枠内に収まります。

1. GitHub で空のリポジトリを作成し、`C:\x_watcher` を push します（`.gitignore` が `monitor_sites.db` / `x_browser_profile/` / `backup/` / `その他/` / `latest_digest.json` を自動除外します）。
   - ※ `git` コマンドが未導入の場合は、GitHub Desktop や `winget install Git.Git` で導入できます。
   ```powershell
   git init
   git add .
   git status   # monitor_sites.db や .env が含まれていないことを必ず確認！
   git commit -m "Initial cloud migration"
   git branch -M main
   git remote add origin https://github.com/YOUR_USERNAME/YOUR_REPO.git
   git push -u origin main
   ```
2. GitHub リポジトリの **Settings → Secrets and variables → Actions → New repository secret** で以下を登録します。

| Secret 名 | 内容 | 必須 |
| :--- | :--- | :---: |
| `DATABASE_URL` | Supabase Transaction Pooler URL（ポート6543） | ✅ |
| `DISCORD_WEBHOOK_URL` | 通常の Discord Webhook URL | ✅ |
| `DISCORD_PRIORITY_WEBHOOK_URL` | 優先通知用 Discord Webhook URL | 任意 |
| `DISCORD_PRIORITY_MENTION` | 例: `@here` | 任意 |
| `GEMINI_API_KEY` | Gemini API キー（AI判定・自動修復用） | 推奨 |
| `GEMINI_MODEL` | 例: `gemini-4-hydrogen` | 任意 |
| `FILTER_KEYWORDS` / `PRIORITY_KEYWORDS` / `EXCLUDE_KEYWORDS` | 全体デフォルトキーワード | 任意 |

3. **Actions** タブを開き、ワークフローを有効化します。`Monitor Sites (Full + Playwright)` を **Run workflow**（`force: true`）で手動実行し、緑チェックになれば監視ワーカー稼働完了です。

---

## Step 4: Vercel に管理画面を公開（PC・スマホ対応）

1. （任意・推奨）Vercel から「今すぐ監視」「AI自動判定ジョブ」を実行するため、GitHub の **Settings → Developer settings → Personal access tokens → Fine-grained tokens** で対象リポジトリ限定のトークンを発行します。
   - 必要な権限: **Repository permissions → Actions: Read and write**
2. [Vercel](https://vercel.com/) に GitHub アカウントでログインし、**Add New → Project** から上記リポジトリをインポートします（Framework Preset は自動で検出されます。Build設定の変更は不要です）。
3. **Environment Variables** に以下を設定します。

| 変数名 | 内容 | 必須 |
| :--- | :--- | :---: |
| `DATABASE_URL` | Supabase Transaction Pooler URL（ポート6543） | ✅ |
| `ADMIN_PASSWORD` | 管理画面ログイン用の強力なパスワード | ✅ |
| `GEMINI_API_KEY` | Shopify/ACRONYM以外の判定補助用 | 推奨 |
| `GITHUB_TOKEN` | 上記 Fine-grained PAT | 推奨 |
| `GITHUB_REPO` | 例: `your-username/x-watcher` | 推奨 |
| `GITHUB_BRANCH` | `main`（省略可） | 任意 |

4. **Deploy** を押せば公開完了です。表示された URL をスマホのホーム画面に追加すれば、外出先からでも監視サイトの追加・編集・即時実行・失敗リセットが行えます。
5. 疎通確認: `https://<あなたのアプリ>.vercel.app/api/health` を開いて `{"db": "postgres", "ok": true}` が返れば成功です。

---

## 運用時のちょっとしたコツ
- **Supabase の無料枠スリープ防止**: Supabase Free は7日間アクセスが無いと一時停止しますが、`monitor.yml` / `fast-http.yml` が毎日 DB にアクセスするため自動で稼働維持されます。
- **Playwright 監視が弾かれるサイト（Cloudflare強め等）**: GitHub Actions のデータセンターIPで失敗するサイトが出た場合は、ローカルPC版の `monitor.py`（`DATABASE_URL` を設定して Supabase を共有）から補完することも可能です。
- **ローカルの既存スクリプト互換性**: `DATABASE_URL` を設定しなければ、これまで通りローカルの `monitor_sites.db` を参照して動きます。
