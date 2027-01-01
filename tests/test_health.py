"""
The Health page and the run records behind it: scheduler.py and
approval_worker.py record each run, and dashboard/health.py turns those
into on-time/late/crashed, failures and "keeps failing".
"""
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Throwaway database for everything below, set before anything reads it.
TMP = Path(tempfile.mkdtemp())
os.environ["JOB_RADAR_DB_PATH"] = str(TMP / "test.db")
os.environ["DRY_RUN"] = "true"

import approval_worker
import scheduler
from dashboard import health
from dashboard.app import app
from db.runs import KEEP_RUNS, finish_run, recent_runs, start_run

# dashboard.app loads the real .env (without overriding what's set above);
# make sure this test can never push to a real hub.
for key in ("HUB_URL", "HUB_PUSH_TOKEN", "TELEGRAM_BOT_TOKEN"):
    os.environ.pop(key, None)

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


def _run(conn, kind, started, finished=None, failures=(), summary=None, live=True):
    run_id = conn.execute(
        "INSERT INTO runs (kind, started_at, finished_at, summary, failures) VALUES (?, ?, ?, ?, ?)",
        (kind, started.isoformat(), finished.isoformat() if finished else None,
         json.dumps(summary or {"live": live}), json.dumps(list(failures))),
    ).lastrowid
    conn.commit()
    return run_id


def test_runs_are_recorded():
    # A real dry run of both cycles on sample data.
    scheduler.run(scrape_live=False, dry_run=True)
    approval_worker.run_approvals(dry_run=True)
    conn = scheduler.get_db()
    scrape = recent_runs(conn, "scrape", 5)
    approvals = recent_runs(conn, "approvals", 5)
    assert len(scrape) == 1 and scrape[0]["finished_at"] and scrape[0]["summary"]["scraped"] > 0
    assert scrape[0]["summary"]["live"] is False and scrape[0]["hub"] is None  # no hub configured
    assert len(approvals) == 1 and approvals[0]["summary"]["drafted"] == scrape[0]["summary"]["approval_requested"]

    # Old runs are pruned per kind.
    for _ in range(KEEP_RUNS["approvals"] + 5):
        finish_run(conn, start_run(conn, "approvals"), {})
    assert conn.execute("SELECT COUNT(*) FROM runs WHERE kind = 'approvals'").fetchone()[0] == KEEP_RUNS["approvals"]
    assert conn.execute("SELECT COUNT(*) FROM runs WHERE kind = 'scrape'").fetchone()[0] == 1
    conn.execute("DELETE FROM runs")
    conn.commit()
    conn.close()


def test_failure_records():
    records = scheduler._failure_records([
        "workday:Nike:manager: network error: 429 Client Error: Too Many Requests for url: https://x",
        "ashby:Acme: Traceback...\nKeyError: 'jobs'",
        "hub_push: HTTP 500: oops",
    ])
    assert records == [
        {"source": "workday:Nike", "error": "429 Too Many Requests"},
        {"source": "ashby:Acme", "error": "KeyError: 'jobs'"},
        {"source": "hub_push", "error": "HTTP 500: oops"},
    ], records


def test_cycle_states():
    conn = scheduler.get_db()
    status = lambda kind: health.cycle_status(recent_runs(conn, kind, 5), kind, NOW)["state"]
    assert status("scrape") == "never"

    _run(conn, "scrape", NOW - timedelta(hours=1), NOW - timedelta(minutes=50))
    assert status("scrape") == "ok"
    _run(conn, "scrape", NOW - timedelta(minutes=5))
    assert status("scrape") == "running"
    conn.execute("UPDATE runs SET started_at = ? WHERE finished_at IS NULL", ((NOW - timedelta(hours=3)).isoformat(),))
    conn.commit()
    assert status("scrape") == "crashed"
    conn.execute("DELETE FROM runs")
    _run(conn, "scrape", NOW - timedelta(hours=5), NOW - timedelta(hours=4, minutes=50))
    assert status("scrape") == "late"

    _run(conn, "approvals", NOW - timedelta(seconds=60), NOW - timedelta(seconds=55))
    assert status("approvals") == "ok"
    conn.execute("DELETE FROM runs")
    conn.commit()
    conn.close()


def test_repeated_failures_and_page():
    conn = scheduler.get_db()
    broken = {"source": "ashby:Moved", "error": "404 Not Found"}
    once = {"source": "lever:Flaky", "error": "ReadTimeout"}
    for i in range(6):
        started = NOW - timedelta(hours=3 * (6 - i))
        failures = [broken] + ([once] if i == 2 else [])
        _run(conn, "scrape", started, started + timedelta(minutes=9), failures,
             {"scraped": 100 + i, "scored": 3, "approval_requested": 1, "closed": 0,
              "scrape_failures": len(failures), "live": True})
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES ('workday_rotation', ?)",
        # Still paused by the real clock too: the /health page below doesn't get NOW.
        (json.dumps({"Nike": {"next": 3, "pause_until": (max(NOW, datetime.now(timezone.utc)) + timedelta(hours=5)).isoformat()},
                     "Adyen": {"next": 0, "pause_until": (NOW - timedelta(hours=1)).isoformat()}}),),
    )
    conn.commit()

    report = health.health(conn, {"companies": [
        {"name": "Blocked BV", "ats": "unknown", "note": "WAF"}, {"name": "Fine BV", "ats": "lever"}]}, now=NOW)
    assert [row["source"] for row in report["repeated"]] == ["ashby:Moved"]  # the one-off timeout isn't listed
    assert report["repeated"][0]["runs"] == 6
    assert report["last_scrape_failures"] == [{"error": "404 Not Found", "calls": 1, "sources": ["ashby:Moved"]}]
    assert [p["company"] for p in report["paused"]] == ["Nike"]
    assert [c["name"] for c in report["parked"]] == ["Blocked BV"]
    conn.close()

    page = app.test_client().get("/health")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "ashby:Moved" in body and "Nike" in body and "Recent search runs" in body  # (the page reads the real companies.yaml)


if __name__ == "__main__":
    test_runs_are_recorded()
    test_failure_records()
    test_cycle_states()
    test_repeated_failures_and_page()
    shutil.rmtree(TMP)
    print("Test passed")
