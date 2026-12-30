"""
What the Health page shows: whether both timers are running, what the last
scrape run did, which sources keep failing, the hub push, and the companies
that are paused or parked. Everything comes from the runs table (db/runs.py),
app_state and companies.yaml -- the page never contacts a job board itself.
"""
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from db.runs import recent_runs

# job-radar.timer runs every 3 hours, job-radar-approvals.timer every ~90s.
# A run counts as late a while after the next one should have started.
LATE_AFTER = {"scrape": timedelta(hours=3, minutes=45), "approvals": timedelta(minutes=10)}
# A run that hasn't finished after this long has crashed, not still running.
CRASHED_AFTER = {"scrape": timedelta(hours=2), "approvals": timedelta(minutes=15)}
# "Keeps failing": failed in at least this many of the last few scrape runs.
REPEAT_WINDOW = 8
REPEAT_MIN = 3


def _parse(timestamp: str | None) -> datetime | None:
    if not timestamp:
        return None
    parsed = datetime.fromisoformat(timestamp)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def ago(moment: datetime | None, now: datetime) -> str:
    if moment is None:
        return "never"
    seconds = int((now - moment).total_seconds())
    if seconds < 0:
        seconds = -seconds
        suffix, prefix = "", "in "
    else:
        suffix, prefix = " ago", ""
    if seconds < 90:
        text = f"{seconds}s"
    elif seconds < 90 * 60:
        text = f"{seconds // 60}m"
    elif seconds < 48 * 3600:
        text = f"{seconds // 3600}h {seconds % 3600 // 60}m"
    else:
        text = f"{seconds // 86400}d"
    return f"{prefix}{text}{suffix}"


def local(moment: datetime | None) -> str:
    return moment.astimezone().strftime("%a %d %b, %H:%M") if moment else ""


def cycle_status(runs: list[dict], kind: str, now: datetime) -> dict:
    """One timer's state: ok, running, late, crashed, or never run."""
    if not runs:
        return {"state": "never", "message": "No run recorded yet."}
    last = runs[0]
    started = _parse(last["started_at"])
    finished = _parse(last["finished_at"])
    status = {"started": started, "started_ago": ago(started, now), "started_local": local(started), "run": last}
    if finished is None:
        if now - started > CRASHED_AFTER[kind]:
            return {**status, "state": "crashed",
                    "message": "The last run never finished -- it crashed. See journalctl for why."}
        return {**status, "state": "running", "message": "Running now."}
    status["duration"] = ago(started, finished).replace(" ago", "")
    if now - started > LATE_AFTER[kind]:
        return {**status, "state": "late",
                "message": "No run since then -- is the timer still enabled? (systemctl list-timers)"}
    return {**status, "state": "ok", "message": ""}


def group_failures(failures: list[dict]) -> list[dict]:
    """One row per kind of error, with the sources it hit -- the same
    grouping as the Telegram digest."""
    groups: dict[str, dict[str, int]] = {}
    for failure in failures:
        sources = groups.setdefault(failure["error"], {})
        sources[failure["source"]] = sources.get(failure["source"], 0) + 1
    rows = [
        {"error": error, "calls": sum(sources.values()), "sources": sorted(sources, key=lambda s: -sources[s])}
        for error, sources in groups.items()
    ]
    return sorted(rows, key=lambda row: -row["calls"])


def repeated_failures(runs: list[dict]) -> list[dict]:
    """Sources that failed in several of the most recent finished runs: a
    board that moved or started blocking, rather than a one-off timeout."""
    finished = [run for run in runs if run["finished_at"] and run["summary"].get("live", True)][:REPEAT_WINDOW]
    counts: dict[str, int] = {}
    last_error: dict[str, str] = {}
    for run in finished:
        for source in {failure["source"] for failure in run["failures"]}:
            counts[source] = counts.get(source, 0) + 1
        for failure in reversed(run["failures"]):
            last_error.setdefault(failure["source"], failure["error"])
    rows = [
        {"source": source, "runs": count, "of": len(finished), "error": last_error[source]}
        for source, count in counts.items() if count >= REPEAT_MIN
    ]
    return sorted(rows, key=lambda row: (-row["runs"], row["source"]))


def workday_paused(conn: sqlite3.Connection, now: datetime) -> list[dict]:
    row = conn.execute("SELECT value FROM app_state WHERE key = 'workday_rotation'").fetchone()
    state = json.loads(row["value"]) if row else {}
    paused = []
    for company, entry in state.items():
        until = _parse(entry.get("pause_until"))
        if until and until > now:
            paused.append({"company": company, "until": local(until), "until_in": ago(until, now)})
    return sorted(paused, key=lambda item: item["company"])


def parked_companies(config: dict) -> list[dict]:
    return sorted(
        ({"name": c["name"], "url": c.get("career_url"), "note": c.get("note", "")}
         for c in config.get("companies", []) if c.get("ats") == "unknown"),
        key=lambda c: c["name"].lower(),
    )


def health(conn: sqlite3.Connection, config: dict, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    scrape_runs = recent_runs(conn, "scrape", 120)
    approval_runs = recent_runs(conn, "approvals", 5)
    last_finished = next((run for run in scrape_runs if run["finished_at"]), None)
    open_jobs = conn.execute("SELECT COUNT(*) FROM jobs WHERE closed_at IS NULL").fetchone()[0]
    cycles = {
        "scrape": cycle_status(scrape_runs, "scrape", now),
        "approvals": cycle_status(approval_runs, "approvals", now),
    }
    return {
        "cycles": cycles,
        "last_scrape": last_finished,
        "last_scrape_failures": group_failures(last_finished["failures"]) if last_finished else [],
        "repeated": repeated_failures(scrape_runs),
        "repeat_min": REPEAT_MIN,
        "history": [
            {**run, "started_local": local(_parse(run["started_at"])),
             "duration": ago(_parse(run["started_at"]), _parse(run["finished_at"])).replace(" ago", "") if run["finished_at"] else None}
            for run in scrape_runs[:12]
        ],
        "paused": workday_paused(conn, now),
        "parked": parked_companies(config),
        "open_jobs": open_jobs,
        "mode": {
            "dry_run": os.environ.get("DRY_RUN", "true").lower() == "true",
            "scrape_live": os.environ.get("SCRAPE_LIVE", "false").lower() == "true",
            "hub": bool(os.environ.get("HUB_URL")),
            "telegram": bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")),
        },
        "problems": sum(1 for c in cycles.values() if c["state"] in ("late", "crashed"))
                    + (1 if last_finished and (last_finished["hub"] or "").startswith("failed") else 0),
    }
