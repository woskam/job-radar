"""
Keeping the job lists clean: jobs the score filtered out live in their own
"Filtered out" list instead of Jobs/Rejected, and prune_filtered() deletes
them a month after they went offline -- never anything you decided on,
anything still online, or anything with a letter attached.
"""
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp())
os.environ["JOB_RADAR_DB_PATH"] = str(TMP / "test.db")
os.environ["DRY_RUN"] = "true"

from dashboard.app import _sidebar_counts, app, get_db
from scheduler import prune_filtered

for key in ("HUB_URL", "HUB_PUSH_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
    os.environ.pop(key, None)

NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)
OLD = "2026-11-01T08:00:00+00:00"
RECENT = "2026-12-20T08:00:00+00:00"
ROWS = {
    # title: (status, rejected_stage, closed_at)
    "Filtered old": ("rejected", "scoring", OLD),
    "Filtered legacy old": ("rejected", None, OLD),
    "Filtered recent": ("rejected", "scoring", RECENT),
    "Filtered online": ("rejected", "scoring", None),
    "Filtered old with letter": ("rejected", "scoring", OLD),
    "Rejected by me old": ("rejected", "approval", OLD),
    "Employer said no": ("rejected", "applied", OLD),
    "Waiting": ("pending_approval", None, None),
}


def _seed():
    conn = get_db()
    ids = {}
    for n, (title, (status, stage, closed)) in enumerate(ROWS.items()):
        ids[title] = conn.execute(
            "INSERT INTO jobs (source, external_id, title, company, url, status, rejected_stage, closed_at, relevance_score) "
            "VALUES ('Acme', ?, ?, 'Acme', 'https://example.com', ?, ?, ?, 0.5)",
            (str(n), title, status, stage, closed),
        ).lastrowid
    conn.execute("INSERT INTO letters (job_id, draft, generated_at) VALUES (?, 'x', CURRENT_TIMESTAMP)",
                 (ids["Filtered old with letter"],))
    conn.commit()
    return conn


def test_lists_and_pruning():
    conn = _seed()
    counts = _sidebar_counts(conn)
    assert counts["rejected"] == 2 and counts["total"] == 3, counts

    client = app.test_client()
    jobs_page = client.get("/").get_data(as_text=True)
    assert "Waiting" in jobs_page and "Filtered online" not in jobs_page
    assert "5 filtered out by their match score" in jobs_page
    rejected_page = client.get("/?status=rejected").get_data(as_text=True)
    assert "Rejected by me old" in rejected_page and "Filtered old" not in rejected_page
    filtered_page = client.get("/?status=filtered").get_data(as_text=True)
    assert "Filtered recent" in filtered_page and "Filtered out" in filtered_page and "Rejected by me" not in filtered_page

    assert prune_filtered(conn, now=NOW) == 2
    left = {r[0] for r in conn.execute("SELECT title FROM jobs")}
    assert left == set(ROWS) - {"Filtered old", "Filtered legacy old"}, left
    assert prune_filtered(conn, now=NOW) == 0
    conn.close()


if __name__ == "__main__":
    test_lists_and_pruning()
    shutil.rmtree(TMP)
    print("Test passed")
