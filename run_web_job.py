"""
Vercel 管理画面から起票された Playwright 非同期ジョブ（web_jobs テーブル）を処理するワーカーCLI。
GitHub Actions の web-job.yml から実行される。

使い方:
  特定ジョブを実行: python run_web_job.py --job-id 123
  未処理キュー実行: python run_web_job.py
"""

from __future__ import annotations

import argparse
import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import db
import monitor


def process_job(conn: db.DBConnection, job_id: int) -> bool:
    job = db.get_web_job(conn, job_id)
    if not job:
        print(f"[警告] job_id={job_id} が見つかりません", file=sys.stderr)
        return False

    job_type = job["job_type"]
    url = job["url"]
    selector = job["selector"]
    print(f"[ジョブ開始] id={job_id} type={job_type} url={url}")
    db.update_web_job(conn, job_id, "running", {"ok": True, "status": "running"})

    try:
        if job_type == "detect_selector":
            raw_res = monitor.detect_selector_with_gemini(url)
            if isinstance(raw_res, dict) and "items" in raw_res:
                result = {k: v for k, v in raw_res.items() if k != "items"}
            else:
                result = raw_res if isinstance(raw_res, dict) else {"ok": False, "error": "不正な判定結果"}
        elif job_type == "test_selector":
            raw_res = monitor.test_fetch_site(url, selector)
            result = raw_res if isinstance(raw_res, dict) else {"ok": False, "error": "不正なテスト結果"}
        else:
            result = {"ok": False, "error": f"未対応のジョブ種別: {job_type}"}

        final_status = "done" if result.get("ok") else "error"
        db.update_web_job(conn, job_id, final_status, result)
        print(f"[ジョブ完了] id={job_id} status={final_status}")
        return final_status == "done"
    except Exception as exc:
        db.update_web_job(conn, job_id, "error", {"ok": False, "error": str(exc)})
        print(f"[ジョブ失敗] id={job_id}: {exc}", file=sys.stderr)
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Process queued web_jobs with Playwright")
    parser.add_argument("--job-id", type=int, default=0, help="実行する特定の web_jobs.id")
    parser.add_argument("--max-jobs", type=int, default=5, help="未指定時に処理する最大件数")
    args = parser.parse_args()

    conn = db.connect_db(monitor.DB_FILE)
    try:
        db.prepare_db(conn)
        if args.job_id > 0:
            ok = process_job(conn, args.job_id)
            return 0 if ok else 1

        rows = conn.execute(
            """
            SELECT id FROM web_jobs
            WHERE status = 'queued'
            ORDER BY created_at ASC, id ASC
            LIMIT ?
            """,
            (max(1, int(args.max_jobs)),),
        ).fetchall()
        if not rows:
            print("処理待ちジョブはありません。")
            return 0

        any_failed = False
        for (jid,) in rows:
            if not process_job(conn, int(jid)):
                any_failed = True
        return 1 if any_failed else 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
