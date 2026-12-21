# 📰 海外ファッション・スニーカー RSS ニュース自動通知ツール

海外の主要ファッション・スニーカーメディアから最新記事・リーク情報を自動取得し、**日本語翻訳＋相場チェックリンク（StockX / スニーカーダンク）付き Embed** で Discord Webhook へ通知します。

既存の **GitHub Actions + Supabase + Vercel** 構成に統合済みのため、PCの電源を切っていても24時間稼働し、スマホから管理画面（`/rss`）でキーワードや対象メディアのON/OFFを切り替えられます。

---

## 1. 監視対象メディア（疎通確認済み）

| メディア | 取得方式 / URL | サムネイル取得 |
| :--- | :--- | :--- |
| Hypebeast (Footwear) | RSS `https://hypebeast.com/footwear/feed` | RSS内 `<img>` |
| Hypebeast (All) | RSS `https://hypebeast.com/feed/` | RSS内 `<img>` |
| Sneaker News | RSS `https://sneakernews.com/feed/` | RSS内 `<img>` |
| Highsnobiety | RSS `https://www.highsnobiety.com/feed/` | 記事ページ `og:image` 補完 |
| Sneaker Bar Detroit | RSS `https://sneakerbardetroit.com/feed/` | 記事ページ `og:image` 補完 |
| Nice Kicks | RSS `https://www.nicekicks.com/feed/` | RSS内 `<img>` |
| House of Heat | `__NEXT_DATA__` 抽出 `https://houseofheat.co/` | Sanity CDN 画像URL |

> **House of Heat について**: 公式の RSS フィード（`/feed`, `/rss.xml`, `/feed.xml`）はすべて `404`（非対応）だったため、トップページの Next.js `__NEXT_DATA__` から軽量 HTTP のみで最新記事と画像を抽出する専用アダプタ（`source_type: "houseofheat_next"`）を組み込んでいます。

---

## 2. セットアップ手順

### A. クラウド運用（おすすめ：GitHub Actions + Supabase + Vercel）

1. **GitHub Secrets へ Webhook URL を登録**（PublicリポジトリにURLを書かないため必須）
   ```powershell
   $wh = Read-Host "Discord Webhook URL"
   $wh | & "C:\Program Files\GitHub CLI\gh.exe" secret set DISCORD_RSS_WEBHOOK_URL --repo wompdtb/x-watcher
   ```
2. **初回既読登録（大量通知防止）**
   ```powershell
   $env:DISCORD_RSS_WEBHOOK_URL = $wh
   $env:DATABASE_URL = "あなたのSupabaseのDATABASE_URL"
   python C:\x_watcher\rss_monitor\monitor.py --init
   ```
3. **テスト送信（最新1件・既読DB未変更）**
   ```powershell
   python C:\x_watcher\rss_monitor\monitor.py --test
   ```
4. **コードを push** すると `.github/workflows/rss-news.yml` が10分おきに自動稼働し、Vercel の **`/rss`** 画面も自動で有効化されます。

> ※ Supabase を使わず GitHub Actions 単体で動かす場合は、`DISCORD_RSS_WEBHOOK_URL` だけ登録すれば `actions/cache` 経由で `rss_monitor/rss_seen.db` の既読状態が自動維持されます。

### B. Windows ローカル実行手順

```powershell
cd C:\x_watcher\rss_monitor
pip install -r ..\requirements.txt
copy .env.example .env
# .env を開いて DISCORD_RSS_WEBHOOK_URL を記入

python monitor.py --init   # 初回のみ: 既存記事を通知せず既読登録
python monitor.py --test   # テスト通知を1件送信
python monitor.py --once   # 1回だけチェックして終了
python monitor.py          # 常駐監視（config.json の間隔、デフォルト10分）
```

---

## 3. キーワード・対象メディアの編集方法

- **クラウド版（Supabase利用時）**：Vercel 管理画面の上部タブ **「📰 海外ニュースRSS」**（`/rss`）からブラウザ・スマホで即変更できます。
- **ローカル版（SQLite利用時）**：`rss_monitor/config.json` を直接編集してください。
  - `include_keywords`: 通知したいキーワード（大文字・小文字無視）
  - `exclude_keywords`: 除外したいノイズキーワード（`GS` など3文字以下の英数字は単語境界で判定するため `bags` 等を誤除外しません）
  - `enabled`: メディアごとの `true` / `false`
  - `filter_mode`: `"keyword"`（一致のみ通知） / `"all"`（除外語以外を全件通知）
  - `check_interval_minutes`: 常駐監視のチェック間隔（分）
