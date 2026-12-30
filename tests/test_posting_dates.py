"""
Posting dates: every spelling the scrapers meet becomes 'YYYY-MM-DD', the
fixtures' dates come through the scrapers, store_jobs keeps a known date
when a later sighting has none, and the dashboard shows Posted/Found.
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp())
os.environ["JOB_RADAR_DB_PATH"] = str(TMP / "test.db")
os.environ["DRY_RUN"] = "true"

from dashboard.app import _posted_on, app, get_db
from scheduler import store_jobs
from scrapers.lever_scraper import parse_search_results as parse_lever
from scrapers.posting_dates import to_date
from scrapers.teamtailor_scraper import parse_search_results as parse_teamtailor
from scrapers.workable_scraper import parse_search_results as parse_workable
from scrapers.workday_scraper import parse_search_results as parse_workday

for key in ("HUB_URL", "HUB_PUSH_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
    os.environ.pop(key, None)

SAMPLES = ROOT / "tests" / "sample_data"


def test_to_date():
    today = date(2026, 12, 30)
    assert to_date("2026-09-11T12:54:15+02:00") == "2026-09-11"
    assert to_date("2026-01-15 10:00:00 UTC") == "2026-01-15"
    assert to_date(1785156639839) == "2026-07-27"  # ms
    assert to_date(1785156639) == "2026-07-27"  # s
    assert to_date("Posted Today", today) == "2026-12-30"
    assert to_date("Posted Yesterday", today) == "2026-12-29"
    assert to_date("Posted 12 Days Ago", today) == "2026-12-18"
    assert to_date("Posted 30+ Days Ago", today) is None
    assert to_date(None) is None and to_date("soon") is None and to_date("2026-13-45") is None


def test_scrapers_carry_the_date():
    lever = parse_lever(json.loads((SAMPLES / "lever_sample.json").read_text()), "x", "X")
    assert lever[0]["posted_at"] == "2026-07-27"
    workable = parse_workable(json.loads((SAMPLES / "workable_sample.json").read_text()), "X")
    assert workable[0]["posted_at"] == "2026-07-16"
    teamtailor = parse_teamtailor(json.loads((SAMPLES / "teamtailor_sample.json").read_text()), "X")
    assert teamtailor[0]["posted_at"] == "2026-09-11"
    workday = parse_workday(json.loads((SAMPLES / "workday_sample.json").read_text()), "h", "s", "X")
    assert workday[0]["posted_at"] == date.today().isoformat()  # "Posted Today"


def test_store_keeps_known_date_and_dashboard_shows_it():
    conn = get_db()
    job = {"source": "Acme", "external_id": "1", "title": "Data lead", "company": "Acme", "location": "Amsterdam",
           "url": "https://example.com/1", "description": None, "posted_at": "2026-12-01"}
    store_jobs(conn, [job], "2026-12-20T08:00:00+00:00")
    store_jobs(conn, [{k: v for k, v in job.items() if k != "posted_at"}], "2026-12-21T08:00:00+00:00")
    no_date = {**job, "external_id": "2", "posted_at": None}
    store_jobs(conn, [no_date], "2026-12-21T08:00:00+00:00")
    rows = {r["external_id"]: r for r in conn.execute("SELECT * FROM jobs")}
    assert rows["1"]["posted_at"] == "2026-12-01"
    assert _posted_on(rows["1"]).startswith("Posted 1 Dec")
    assert _posted_on(rows["2"]).startswith("Found 21 Dec")
    conn.execute("UPDATE jobs SET status = 'pending_approval', relevance_score = 0.9")
    conn.commit()
    conn.close()
    page = app.test_client().get("/?status=pending_approval").get_data(as_text=True)
    assert "Posted 1 Dec" in page and "Found 21 Dec" in page


if __name__ == "__main__":
    test_to_date()
    test_scrapers_carry_the_date()
    test_store_keeps_known_date_and_dashboard_shows_it()
    shutil.rmtree(TMP)
    print("Test passed")
