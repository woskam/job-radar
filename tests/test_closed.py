"""
Closed postings (closed_at set by scheduler.close_missing): hidden from
Needs review / Draft letters by default, labelled everywhere, never
approved from the dashboard, and never given a letter by the approval
worker -- that used to write one without the job text.
"""
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Throwaway database, set before anything reads the path.
TMP = Path(tempfile.mkdtemp())
os.environ["JOB_RADAR_DB_PATH"] = str(TMP / "test.db")
os.environ["DRY_RUN"] = "true"

import approval_worker
from dashboard.app import app, get_db

# dashboard.app loads the real .env (without overriding the above): keep
# this test away from real Telegram/hub credentials.
for key in ("HUB_URL", "HUB_PUSH_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
    os.environ.pop(key, None)

ORIGIN = {"Origin": "http://localhost"}
CLOSED_AT = "2025-12-11T11:00:07+00:00"


def add_job(conn, ext_id, status, closed_at=None, title="Product Manager"):
    return conn.execute(
        "INSERT INTO jobs (source, external_id, title, company, location, url, description, status, closed_at, relevance_score) "
        "VALUES ('Acme', ?, ?, 'Acme', 'Amsterdam', 'https://example.com/' || ?, 'We zoeken een productmanager.', ?, ?, 0.9)",
        (ext_id, title, ext_id, status, closed_at),
    ).lastrowid


def test_lists_and_job_page():
    conn = get_db()
    open_pending = add_job(conn, "1", "pending_approval")
    closed_pending = add_job(conn, "2", "pending_approval", CLOSED_AT, title="Gone Manager")
    conn.commit()
    conn.close()
    client = app.test_client()

    page = client.get("/?status=pending_approval").get_data(as_text=True)
    assert f"REF-{open_pending}" in page and f"REF-{closed_pending}" not in page
    assert "1 more is hidden" in page
    page = client.get("/?status=pending_approval&closed=1").get_data(as_text=True)
    assert f"REF-{closed_pending}" in page and "closed 11 Dec 2025" in page
    # The sidebar's Needs review count leaves the closed one out.
    assert '<span>Needs review</span><span class="mono count">1</span>' in page

    page = client.get(f"/job/{closed_pending}").get_data(as_text=True)
    assert "Closed 11 Dec 2025" in page and "No letter can be written" in page
    assert "Approve (write letter)" not in page
    assert "Approve (write letter)" in client.get(f"/job/{open_pending}").get_data(as_text=True)

    # Approving it anyway (e.g. from the list's dropdown) is refused.
    response = client.post(f"/job/{closed_pending}/status", data={"status": "approved"}, headers=ORIGIN)
    assert response.status_code == 302 and "closed_notice=1" in response.headers["Location"]
    conn = get_db()
    assert conn.execute("SELECT status FROM jobs WHERE id = ?", (closed_pending,)).fetchone()[0] == "pending_approval"
    conn.close()
    # Rejecting it still works.
    client.post(f"/job/{closed_pending}/status", data={"status": "rejected"}, headers=ORIGIN)


def test_worker_skips_closed():
    conn = get_db()
    open_approved = add_job(conn, "3", "approved")
    closed_approved = add_job(conn, "4", "approved", CLOSED_AT)
    conn.commit()
    conn.close()

    result = approval_worker.run_approvals(dry_run=True)
    assert result["drafted"] == 1 and result["closed_skipped"] == 1, result

    conn = sqlite3.connect(os.environ["JOB_RADAR_DB_PATH"])
    assert conn.execute("SELECT status FROM jobs WHERE id = ?", (open_approved,)).fetchone()[0] == "letter_drafted"
    status, stage = conn.execute("SELECT status, rejected_stage FROM jobs WHERE id = ?", (closed_approved,)).fetchone()
    assert (status, stage) == ("rejected", "closed")
    assert conn.execute("SELECT COUNT(*) FROM letters WHERE job_id = ?", (closed_approved,)).fetchone()[0] == 0
    conn.close()


if __name__ == "__main__":
    test_lists_and_job_page()
    test_worker_skips_closed()
    shutil.rmtree(TMP)
    print("Test passed")
