"""
A record of every scheduler.py and approval_worker.py run, for the
dashboard's Health page: when each cycle last ran, what it did, and which
sources failed -- instead of having to read journalctl.

Started before the run does its work and finished after, so a run that
crashed halfway leaves a row without finished_at behind.
"""
import json
import sqlite3
from datetime import datetime, timezone

# The approvals cycle runs every ~90s; a handful of its runs is plenty to
# show it's alive. Scrape runs (every 3h) are kept for about two weeks, so
# the Health page can tell a source that failed once from one that's broken.
KEEP_RUNS = {"scrape": 120, "approvals": 40}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def start_run(conn: sqlite3.Connection, kind: str) -> int:
    run_id = conn.execute("INSERT INTO runs (kind, started_at) VALUES (?, ?)", (kind, _now())).lastrowid
    conn.execute(
        "DELETE FROM runs WHERE kind = ? AND id NOT IN (SELECT id FROM runs WHERE kind = ? ORDER BY id DESC LIMIT ?)",
        (kind, kind, KEEP_RUNS.get(kind, 50)),
    )
    conn.commit()
    return run_id


def finish_run(conn: sqlite3.Connection, run_id: int, summary: dict,
               failures: list[dict] | None = None, hub: str | None = None) -> None:
    conn.execute(
        "UPDATE runs SET finished_at = ?, summary = ?, failures = ?, hub = ? WHERE id = ?",
        (_now(), json.dumps(summary), json.dumps(failures or []), hub, run_id),
    )
    conn.commit()


def recent_runs(conn: sqlite3.Connection, kind: str, limit: int) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM runs WHERE kind = ? ORDER BY id DESC LIMIT ?", (kind, limit)
    ).fetchall()
    runs = []
    for row in rows:
        run = dict(row)
        run["summary"] = json.loads(run["summary"] or "{}")
        run["failures"] = json.loads(run["failures"] or "[]")
        runs.append(run)
    return runs
