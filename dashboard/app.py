import io
import json
from datetime import datetime
import os
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from flask import Flask, redirect, render_template, request, send_file, url_for

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# A fresh install has no profile.yaml/.env yet, and the letter modules
# imported below read profile.yaml at import -- create both from their
# templates first; needs_setup() then sends you through /setup.
from dashboard.first_run import ensure_config_files, needs_setup

FIRST_RUN_CREATED = ensure_config_files()

# Same .env as scheduler.py and approval_worker.py -- before this, the
# dashboard only saw DRY_RUN/API keys exported in its own shell, so it
# silently ran in DRY_RUN (mock letters) even with DRY_RUN=false in .env.
load_dotenv(ROOT / ".env")

from db.migrations import ensure_columns
from letters.cv_builder import build_cv_docx, build_cv_pdf
from letters.cv_formats import CV_FORMATS
from letters.cv_short_builder import CV_SHORT_PATH_NL, build_short_cv_docx, build_short_cv_pdf, load_short_cv_data
from letters.cv_tailor import generate_cv_variant, save_cv_variant
from letters.document_style import DEFAULT_FONT, FONT_OPTIONS, SENDER
from letters.generator import (
    CV_PATH_NL,
    detect_language,
    generate_letter,
    load_cv,
    load_projects,
    save_letter,
)
from letters.interview_prep import generate_interview_prep, save_interview_prep
from letters.llm import ModelReplyError
from matching.scorer import load_config, load_profile, rescore_open_jobs, score_breakdown

from dashboard import settings as settings_store
from dashboard.health import health as health_report
import letters.cv_tailor
import letters.generator
import letters.interview_prep
from letters import llm
from letters.description_fetcher import fetch_posting, usable
from letters import letter_style
from letters.letter_style import LANGUAGE_NAMES, letter_language

DRY_RUN = os.environ.get("DRY_RUN", "true").lower() == "true"

DB_PATH = Path(os.environ.get("JOB_RADAR_DB_PATH", ROOT / "db" / "job_radar.db"))
SCHEMA_PATH = ROOT / "db" / "schema.sql"

app = Flask(__name__)

# The dashboard has no login, so two browser-side attacks matter even on
# 127.0.0.1, and more so now that /settings can change profile.yaml and
# the letter material:
# - CSRF: any website open in the same browser can make it POST a form to
#   http://127.0.0.1:5000/... -- the browser sends it, cookies or not.
#   Every state-changing request must carry an Origin (or, failing that, a
#   Referer) naming this dashboard itself; browsers set those headers and
#   a page on another site can't forge them.
# - DNS rebinding: a site can point its own hostname at 127.0.0.1 and then
#   read pages as "same origin". The Host header still carries that foreign
#   name, so only hosts this dashboard is actually reached under are served.
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
LOOPBACK_ADDRS = {"127.0.0.1", "::1"}


def _allowed_hosts() -> set[str]:
    hosts = set(LOOPBACK_HOSTS)
    configured = os.environ.get("DASHBOARD_HOST", "")
    if configured and configured not in ("0.0.0.0", "::"):
        hosts.add(configured)
    hosts.update(h.strip() for h in os.environ.get("DASHBOARD_ALLOWED_HOSTS", "").split(",") if h.strip())
    return hosts


def _hostname(netloc: str) -> str:
    # "127.0.0.1:5000" -> "127.0.0.1", "[::1]:5000" -> "::1"
    if netloc.startswith("["):
        return netloc[1:netloc.find("]")]
    return netloc.rsplit(":", 1)[0] if netloc.count(":") == 1 else netloc


@app.before_request
def _reject_foreign_requests():
    if _hostname(request.host) not in _allowed_hosts():
        return "Unknown host -- see DASHBOARD_ALLOWED_HOSTS in README.md", 403
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    source = request.headers.get("Origin") or request.headers.get("Referer") or ""
    if urlsplit(source).netloc != request.host:
        return "Cross-site request refused", 403
    return None


SETUP_STEPS = ["details", "search", "cv", "ai", "telegram", "done"]
SETUP_SKIP_COOKIE = "setup_skipped"


@app.before_request
def _send_to_setup():
    # Until your own name and CV are in, every page leads to the setup --
    # unless you chose to look around first (a plain cookie; nothing
    # security-relevant hangs on it).
    if request.method != "GET" or request.endpoint in (None, "static") or (request.endpoint or "").startswith("setup"):
        return None
    if request.cookies.get(SETUP_SKIP_COOKIE) or not needs_setup(load_profile()):
        return None
    return redirect(url_for("setup", step=SETUP_STEPS[0]))

# Status pill colors, from the design handoff -- extended with 'approved' and
# 'sent', which weren't in the original handoff but do exist here, following
# the same oklch(0.95 .. )/oklch(0.45 ..) formula.
STATUS_META = {
    "pending_approval": {"label": "Needs review", "bg": "#F4F1EA", "fg": "#6E6A63"},
    # Approved, but the job text couldn't be fetched: no letter until it's pasted in.
    "needs_text": {"label": "Needs job text", "bg": "#FBEEEC", "fg": "#8A3A30"},
    "approved": {"label": "Writing letter", "bg": "#F4F1EA", "fg": "#6E6A63"},
    "letter_drafted": {"label": "Letter ready", "bg": "oklch(0.95 0.035 95)", "fg": "oklch(0.45 0.08 80)"},
    "reviewed": {"label": "Reviewed", "bg": "oklch(0.95 0.03 215)", "fg": "oklch(0.45 0.09 215)"},
    "sent": {"label": "Sent", "bg": "oklch(0.95 0.05 145)", "fg": "oklch(0.45 0.1 145)"},
    "interview": {"label": "Interview", "bg": "oklch(0.95 0.04 300)", "fg": "oklch(0.45 0.1 300)"},
    "rejected": {"label": "Rejected", "bg": "#FAF3F2", "fg": "#8A5A55"},
    # Not a real value of jobs.status (that stays 'rejected') -- a pseudo-status
    # for filtering/browsing the subset of rejections where rejected_stage is
    # 'applied' or 'interview' (the employer said no, not a self-reject).
    "rejected_by_employer": {"label": "Rejected by employer", "bg": "#FAF3F2", "fg": "#8A5A55"},
    # Also a pseudo-status: rejected by the score before you ever saw it.
    "filtered": {"label": "Filtered out", "bg": "#F2F0EA", "fg": "#8C877F"},
}
# Rejected by the score (or by an old cycle that didn't record a stage) -- the
# bulk of the table, kept out of Jobs and Rejected so those show what you saw.
FILTERED_SQL = "(status = 'rejected' AND (rejected_stage = 'scoring' OR rejected_stage IS NULL))"
DEFAULT_STATUS_META = {"label": "Unknown", "bg": "#F4F1EA", "fg": "#6E6A63"}
REJECTED_BY_EMPLOYER_STAGES = ("applied", "interview")


def _font_choice() -> dict:
    return FONT_OPTIONS.get(request.args.get("font", DEFAULT_FONT), FONT_OPTIONS[DEFAULT_FONT])


_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]+')


def _clean_filename_part(text: str) -> str:
    cleaned = _INVALID_FILENAME_CHARS.sub(" ", text)
    return re.sub(r"\s+", " ", cleaned).strip()


def _letter_filename(job: dict, extension: str) -> str:
    company = _clean_filename_part(job["company"])
    title = _clean_filename_part(job["title"])
    safe = f"Cover Letter - {company} - {title}"[:120].strip()
    return f"{safe}.{extension}"


def _job_cv_filename(job: dict, extension: str) -> str:
    company = _clean_filename_part(job["company"])
    title = _clean_filename_part(job["title"])
    safe = f"CV - {company} - {title}"[:120].strip()
    return f"{safe}.{extension}"


def status_meta(status: str) -> dict:
    return STATUS_META.get(status, DEFAULT_STATUS_META)


REMOTE_PREFIX_RE = re.compile(r"(?i)^remote[,\s]+(.+)")


def _normalize_city(location: str) -> str:
    # Different platforms format the same city wildly differently -- EY's
    # SuccessFactors appends "NL, 1083 HP", Workday sometimes adds a state/
    # province, Radancy tacks on "+7 more..." for ambiguous multi-location
    # postings -- but the city name itself is consistently the first
    # comma-separated segment across every platform seen in this project.
    # Used only for the location filter's suggestion list: the underlying
    # filter is still a substring match against the raw location, so
    # picking the clean "Amsterdam" suggestion correctly matches every
    # differently-formatted Amsterdam variant, not just one exact string.
    location = location.strip()

    # Remote-first postings (GitLab confirmed live: "Remote, Netherlands",
    # "Remote Ireland") flip this -- the informative part is the
    # country/region *after* "Remote", not the word "Remote" itself. Taking
    # the first comma segment there would collapse every remote posting from
    # every country into one meaningless "Remote" bucket.
    remote_match = REMOTE_PREFIX_RE.match(location)
    if remote_match:
        location = remote_match.group(1)

    # Postings with multiple locations use ";" as a secondary separator
    # (e.g. "Remote, Canada; Remote, United Kingdom") -- keep just the first.
    location = location.split(";")[0].strip()
    return location.split(",")[0].strip()


def get_db() -> sqlite3.Connection:
    # Waits up to 30s for a running scrape/approvals cycle to finish a write,
    # instead of SQLite's default 5s and then a 500 on your click.
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    # Same as scheduler.py's get_db: on a fresh install the dashboard is
    # usually started before the first scrape run has created the tables.
    conn.executescript(SCHEMA_PATH.read_text())
    ensure_columns(conn)
    return conn


# Statuses that are still work for you. A posting the scheduler found closed
# (closed_at: the company's board was fully scraped and it wasn't there) is
# hidden from these by default -- there's nothing left to review or apply
# to. Nothing about the job changes: if it comes back online, store_jobs
# clears closed_at and it's back in the list.
OPEN_WORK_STATUSES = ("pending_approval", "needs_text", "approved", "letter_drafted")
# "Needs review" lists both: a job waiting for your yes, and one you said yes
# to that waits for its job text.
REVIEW_STATUSES = ("pending_approval", "needs_text")


def _sidebar_counts(conn: sqlite3.Connection) -> dict:
    return {
        "total": conn.execute(f"SELECT COUNT(*) FROM jobs WHERE status != 'new' AND NOT {FILTERED_SQL}").fetchone()[0],
        "pending_approval": conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE status IN ('pending_approval', 'needs_text') AND closed_at IS NULL").fetchone()[0],
        "letter_drafted": conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE status = 'letter_drafted' AND closed_at IS NULL").fetchone()[0],
        "sent": conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'sent'").fetchone()[0],
        "interview": conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'interview'").fetchone()[0],
        "rejected": conn.execute(f"SELECT COUNT(*) FROM jobs WHERE status = 'rejected' AND NOT {FILTERED_SQL}").fetchone()[0],
        "rejected_by_employer": conn.execute(
            f"SELECT COUNT(*) FROM jobs WHERE status = 'rejected' AND rejected_stage IN "
            f"({','.join('?' for _ in REJECTED_BY_EMPLOYER_STAGES)})",
            REJECTED_BY_EMPLOYER_STAGES,
        ).fetchone()[0],
    }


PAGE_SIZE = 50
SCORE_OPTIONS = ["0.5", "0.6", "0.65", "0.7", "0.75", "0.8", "0.9", "1.0"]
STRONG_MATCH_THRESHOLD = 0.80


@app.route("/")
def index():
    title = request.args.get("title", "").strip()
    company = request.args.get("company", "").strip()
    location = request.args.get("location", "").strip()
    status = request.args.get("status", "").strip()
    min_score = request.args.get("min_score", "").strip()
    show_closed = request.args.get("closed") == "1"
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1

    where = ["status != 'new'"]
    params: list = []

    if title:
        where.append("title LIKE ?")
        params.append(f"%{title}%")
    if company:
        where.append("company = ?")
        params.append(company)
    if location:
        where.append("location LIKE ?")
        params.append(f"%{location}%")
    if status == "rejected_by_employer":
        where.append(
            f"status = 'rejected' AND rejected_stage IN ({','.join('?' for _ in REJECTED_BY_EMPLOYER_STAGES)})"
        )
        params.extend(REJECTED_BY_EMPLOYER_STAGES)
    elif status == "pending_approval":
        where.append("status IN (?, ?)")
        params.extend(REVIEW_STATUSES)
    elif status == "filtered":
        where.append(FILTERED_SQL)
    elif status == "rejected":
        where.append(f"status = 'rejected' AND NOT {FILTERED_SQL}")
    elif status:
        where.append("status = ?")
        params.append(status)
    if min_score:
        try:
            where.append("relevance_score >= ?")
            params.append(float(min_score))
        except ValueError:
            pass

    conn = get_db()
    hidden_closed = 0
    if status in OPEN_WORK_STATUSES and not show_closed:
        hidden_closed = conn.execute(
            f"SELECT COUNT(*) FROM jobs WHERE {' AND '.join(where)} AND closed_at IS NOT NULL", params
        ).fetchone()[0]
        where.append("closed_at IS NULL")
    hidden_filtered = 0
    if not status:
        hidden_filtered = conn.execute(
            f"SELECT COUNT(*) FROM jobs WHERE {' AND '.join(where)} AND {FILTERED_SQL}", params
        ).fetchone()[0]
        where.append(f"NOT {FILTERED_SQL}")
    where_sql = " AND ".join(where)

    total = conn.execute(f"SELECT COUNT(*) FROM jobs WHERE {where_sql}", params).fetchone()[0]
    total_pages = max(1, -(-total // PAGE_SIZE))  # ceil division
    page = min(page, total_pages)
    offset = (page - 1) * PAGE_SIZE

    jobs = conn.execute(
        f"SELECT * FROM jobs WHERE {where_sql} ORDER BY relevance_score DESC LIMIT ? OFFSET ?",
        params + [PAGE_SIZE, offset],
    ).fetchall()

    statuses = [
        r["status"] for r in conn.execute(
            "SELECT DISTINCT status FROM jobs WHERE status != 'new' ORDER BY status"
        ).fetchall()
    ]
    # Insert the employer-rejection pseudo-status right after the plain
    # 'rejected' one it's a subset of, but only once such a row actually
    # exists (same "only show what's observed" spirit as the query above).
    if "rejected" in statuses and conn.execute(
        f"SELECT 1 FROM jobs WHERE status = 'rejected' AND rejected_stage IN "
        f"({','.join('?' for _ in REJECTED_BY_EMPLOYER_STAGES)}) LIMIT 1",
        REJECTED_BY_EMPLOYER_STAGES,
    ).fetchone():
        statuses.insert(statuses.index("rejected") + 1, "rejected_by_employer")
    if "rejected" in statuses:
        statuses.append("filtered")
    companies = [
        r["company"] for r in conn.execute(
            "SELECT DISTINCT company FROM jobs WHERE status != 'new' AND company IS NOT NULL ORDER BY company"
        ).fetchall()
    ]
    # Scoped to the currently selected company (if any) -- so picking a
    # company narrows the location suggestions to ones that actually occur
    # for it, instead of every location across the whole database.
    location_where = "status != 'new' AND location IS NOT NULL"
    location_params: list = []
    if company:
        location_where += " AND company = ?"
        location_params.append(company)
    raw_locations = [
        r["location"] for r in conn.execute(
            f"SELECT DISTINCT location FROM jobs WHERE {location_where}", location_params
        ).fetchall()
    ]
    locations = sorted({_normalize_city(l) for l in raw_locations if l})
    kpis = {
        "strong_matches": conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE relevance_score >= ? AND closed_at IS NULL AND status != 'rejected'",
            (STRONG_MATCH_THRESHOLD,),
        ).fetchone()[0],
        "pending_approval": conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE status IN ('pending_approval', 'needs_text') AND closed_at IS NULL"
        ).fetchone()[0],
        "letter_drafted": conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE status = 'letter_drafted' AND closed_at IS NULL"
        ).fetchone()[0],
        "new_today": conn.execute(
            f"SELECT COUNT(*) FROM jobs WHERE date(scraped_at) = date('now') AND NOT {FILTERED_SQL}"
        ).fetchone()[0],
    }
    sidebar_counts = _sidebar_counts(conn)
    conn.close()

    filters = {
        "title": title,
        "company": company,
        "location": location,
        "status": status,
        "min_score": min_score,
    }
    return render_template(
        "index.html",
        hidden_closed=hidden_closed,
        hidden_filtered=hidden_filtered,
        show_closed=show_closed,
        closed_on=_closed_on,
        posted_on=_posted_on,
        jobs=jobs,
        statuses=statuses,
        companies=companies,
        locations=locations,
        score_options=SCORE_OPTIONS,
        filters=filters,
        page=page,
        total_pages=total_pages,
        total=total,
        kpis=kpis,
        sidebar_counts=sidebar_counts,
        status_meta=status_meta,
        strong_match_threshold=STRONG_MATCH_THRESHOLD,
    )


def _closed_on(job) -> str:
    """'11 Dec' for a closed job, '' for an open one."""
    if not job["closed_at"]:
        return ""
    when = datetime.fromisoformat(job["closed_at"]).astimezone()
    return when.strftime("%-d %b" if when.year == datetime.now().year else "%-d %b %Y")


def _posted_on(job) -> str:
    """'Posted 12 Dec' when the source gave a date, otherwise 'Found 12 Dec'
    (when Job Radar first saw it). The year only when it isn't this year."""
    keys = job.keys()
    raw = job["posted_at"] if "posted_at" in keys else None
    label = "Posted"
    if not raw:
        raw, label = (job["scraped_at"] if "scraped_at" in keys else None), "Found"
    if not raw:
        return ""
    try:
        when = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if when.tzinfo:
        when = when.astimezone()
    fmt = "%-d %b" if when.year == datetime.now().year else "%-d %b %Y"
    return f"{label} {when.strftime(fmt)}"


def _match_strength(value: float) -> str:
    if value >= 0.7:
        return "strong"
    if value >= 0.3:
        return "average"
    return "weak"


def _match_reasons(job: dict) -> list[dict]:
    # No made-up criteria -- only the components matching/scorer.py actually
    # uses to compute the score.
    breakdown = score_breakdown(job, load_config())
    if breakdown["excluded"]:
        return [{"label": "Title contains an exclusion word", "value": "weak"}]
    location_strength = (
        "strong" if breakdown["location_score"] >= 1.0 else ("weak" if breakdown["penalty"] < 0 else "average")
    )
    return [
        {"label": "Title/role match", "value": _match_strength(breakdown["title_score"])},
        {"label": "Location", "value": location_strength},
    ]


def _timeline(job: dict, letter: sqlite3.Row | None, interview_prep: sqlite3.Row | None) -> list[dict]:
    # Three fixed progress steps regardless of outcome, so a rejection at any
    # point in the funnel (self-rejected before sending, or the employer
    # saying no after applying or after an interview) is visually distinct --
    # each reached-state is derived from data that survives a later status
    # overwrite to 'rejected' (letter/sent_at/interview_prep rows don't get
    # deleted, unlike job['status'] itself).
    reviewed_reached = letter is not None
    sent_reached = bool(job["sent_at"])
    interview_reached = (
        interview_prep is not None or job["status"] == "interview" or job["rejected_stage"] == "interview"
    )

    steps = [
        {
            "label": "Reviewed",
            "reached": reviewed_reached,
            "submeta": (letter["generated_at"] if letter else None) or "not yet",
        },
        {
            "label": "Sent",
            "reached": sent_reached,
            "submeta": job["sent_at"] or "not yet",
        },
        {
            "label": "Interview",
            "reached": interview_reached,
            "submeta": (interview_prep["generated_at"] if interview_prep else None)
            or ("not yet" if not interview_reached else "-"),
        },
    ]
    if job["status"] == "rejected":
        steps.append({
            "label": "Rejected",
            "reached": True,
            "submeta": job["rejected_reason"] or "no reason given",
            "danger": True,
        })
    return steps


# Addresses in a posting that are about something else than applying:
# privacy/data-protection contacts, no-reply senders, accessibility requests.
NOT_FOR_APPLYING = re.compile(r"privacy|gdpr|dpo|data.?protection|no.?reply|donotreply|accessib|accommodat|abuse|security|press|media|webmaster", re.I)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
MAX_APPLY_EMAILS = 3


def _application_emails(description: str | None) -> list[str]:
    """Email addresses the posting itself mentions, most likely the one to
    apply to -- shown as a choice, never used without you clicking it."""
    found = []
    for address in EMAIL_RE.findall(description or ""):
        address = address.rstrip(".")
        if NOT_FOR_APPLYING.search(address) or address.lower() in (a.lower() for a in found):
            continue
        found.append(address)
    return found[:MAX_APPLY_EMAILS]


def _apply_context(job, letter) -> dict | None:
    """What the Apply steps need: only once there's a letter, and only until
    it's marked sent. Nothing here sends anything -- the steps open your own
    mail client or the employer's page, and you mark it sent yourself."""
    if not letter or job["status"] in ("sent", "interview", "rejected"):
        return None
    language = letter["language"] or detect_language(letter["final_text"] or letter["draft"] or "")
    word = "Sollicitatie" if language == "nl" else "Application"
    return {
        "emails": _application_emails(job["description"]),
        "subject": f"{word}: {job['title']}",
        "language": language,
    }


@app.route("/job/<int:job_id>")
def job_detail(job_id):
    conn = get_db()
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    letter = conn.execute(
        "SELECT * FROM letters WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    interview_prep = conn.execute(
        "SELECT * FROM interview_preps WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    cv_variant_row = conn.execute(
        "SELECT * FROM cv_variants WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    sidebar_counts = _sidebar_counts(conn)
    conn.close()
    cv_variant = None
    if cv_variant_row:
        cv_variant = {
            "data": json.loads(cv_variant_row["data"]),
            "missing_terms": json.loads(cv_variant_row["missing_terms"] or "[]"),
            "generated_at": cv_variant_row["generated_at"],
        }
    return render_template(
        "job_detail.html",
        job=job,
        letter=letter,
        interview_prep=interview_prep,
        cv_variant=cv_variant,
        apply=_apply_context(job, letter),
        saved=request.args.get("saved"),
        regenerated=request.args.get("regenerated"),
        prep_generated=request.args.get("prep_generated"),
        cv_regenerated=request.args.get("cv_regenerated"),
        letter_error=request.args.get("letter_error"),
        prep_error=request.args.get("prep_error"),
        cv_error=request.args.get("cv_error"),
        closed_on=_closed_on(job),
        posted_on=_posted_on(job),
        closed_notice=request.args.get("closed_notice"),
        text_problem=request.args.get("text_problem"),
        approved_notice=request.args.get("approved"),
        text_saved=request.args.get("text_saved"),
        status_meta=status_meta,
        sidebar_counts=sidebar_counts,
        match_reasons=_match_reasons(dict(job)),
        timeline=_timeline(job, letter, interview_prep),
        font_options=FONT_OPTIONS,
        selected_font=request.args.get("font", DEFAULT_FONT),
        all_projects=load_projects(),
        letter_layouts=letter_style.LAYOUT_CHOICES,
    )


@app.route("/job/<int:job_id>/save", methods=["POST"])
def save_draft(job_id):
    final_text = request.form["final_text"]
    conn = get_db()
    letter = conn.execute(
        "SELECT id FROM letters WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    if letter:
        conn.execute(
            "UPDATE letters SET final_text = ?, edited = 1 WHERE id = ?",
            (final_text, letter["id"]),
        )
    else:
        # Can happen if a job was approved via the dashboard but the letter
        # generator (approval_worker.py) hasn't run yet -- without this, a
        # manually typed letter here would silently be lost.
        conn.execute(
            "INSERT INTO letters (job_id, draft, final_text, generated_at, edited) "
            "VALUES (?, ?, ?, CURRENT_TIMESTAMP, 1)",
            (job_id, final_text, final_text),
        )
    conn.execute("UPDATE jobs SET status = 'reviewed' WHERE id = ?", (job_id,))
    conn.commit()
    conn.close()
    return redirect(url_for("job_detail", job_id=job_id, saved=1))


@app.route("/job/<int:job_id>/regenerate", methods=["POST"])
def regenerate_letter(job_id):
    feedback = request.form.get("feedback", "").strip()
    project_ids = request.form.getlist("project_ids")
    chosen_language = request.form.get("language", "")
    layout = request.form.get("layout", "")
    layout = layout if layout in letter_style.LAYOUT_CHOICES else None
    if not feedback and not project_ids and chosen_language not in LANGUAGE_NAMES and not layout:
        return redirect(url_for("job_detail", job_id=job_id))

    conn = get_db()
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    letter = conn.execute(
        "SELECT * FROM letters WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    conn.close()

    previous_draft = (letter["final_text"] or letter["draft"] or "") if letter else ""
    if chosen_language in LANGUAGE_NAMES:
        language = chosen_language
        if letter and letter["language"] and chosen_language != letter["language"]:
            feedback = (feedback + "\n" if feedback else "") + (
                f"Write it in {LANGUAGE_NAMES[chosen_language]} this time (the previous draft was in "
                f"{LANGUAGE_NAMES.get(letter['language'], 'another language')})."
            )
    else:
        language = (letter["language"] if letter else None) or letter_language(job["description"] or job["title"] or "")
    if layout:
        feedback = (feedback + "\n" if feedback else "") + (
            f"Rebuild it with the \"{letter_style.LAYOUT_CHOICES[layout]}\" layout described in the style rules -- "
            "a new structure, not the previous draft with its paragraphs moved around."
        )

    try:
        draft = generate_letter(
            dict(job),
            cv_text=load_cv(language),
            projects=load_projects(),
            dry_run=DRY_RUN,
            language=language,
            previous_draft=previous_draft,
            feedback=feedback,
            selected_project_ids=project_ids or None,
            layout=layout,
        )
    except ModelReplyError as exc:
        return redirect(url_for("job_detail", job_id=job_id, letter_error=str(exc)))

    conn = get_db()
    save_letter(conn, job_id, draft, language=language)
    conn.close()
    return redirect(url_for("job_detail", job_id=job_id, regenerated=1))


@app.route("/job/<int:job_id>/interview_prep", methods=["POST"])
def interview_prep(job_id):
    conn = get_db()
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    letter = conn.execute(
        "SELECT * FROM letters WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    conn.close()

    letter_text = (letter["final_text"] or letter["draft"] or "") if letter else ""
    language = (letter["language"] if letter else None) or letter_language(job["description"] or job["title"] or "")

    try:
        content = generate_interview_prep(
            dict(job),
            cv_text=load_cv(language),
            projects=load_projects(),
            dry_run=DRY_RUN,
            language=language,
            letter_text=letter_text,
        )
    except ModelReplyError as exc:
        return redirect(url_for("job_detail", job_id=job_id, prep_error=str(exc)))

    conn = get_db()
    save_interview_prep(conn, job_id, content)
    conn.close()
    return redirect(url_for("job_detail", job_id=job_id, prep_generated=1))


@app.route("/job/<int:job_id>/regenerate_cv", methods=["POST"])
def regenerate_cv(job_id):
    conn = get_db()
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    letter = conn.execute(
        "SELECT * FROM letters WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    conn.close()

    language = (letter["language"] if letter else None) or letter_language(job["description"] or job["title"] or "")
    cv_data = load_short_cv_data(language)
    variant_data, missing_terms, fallback_reason = generate_cv_variant(dict(job), cv_data, language, DRY_RUN)

    conn = get_db()
    save_cv_variant(conn, job_id, variant_data, missing_terms, language)
    conn.close()
    if fallback_reason:
        return redirect(url_for("job_detail", job_id=job_id, cv_error=f"Kept the previous CV -- {fallback_reason}"))
    return redirect(url_for("job_detail", job_id=job_id, cv_regenerated=1))


@app.route("/job/<int:job_id>/cv_download.docx")
def job_cv_download_docx(job_id):
    conn = get_db()
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    cv_variant = conn.execute(
        "SELECT * FROM cv_variants WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    conn.close()
    if not cv_variant:
        return "no CV variant for this job", 404

    font = _font_choice()
    doc = build_short_cv_docx(
        language=cv_variant["language"], font_name=font["docx"], data=json.loads(cv_variant["data"]),
        cv_format=_cv_format_choice(),
    )
    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name=_job_cv_filename(dict(job), "docx"),
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


@app.route("/job/<int:job_id>/cv_download.pdf")
def job_cv_download_pdf(job_id):
    conn = get_db()
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    cv_variant = conn.execute(
        "SELECT * FROM cv_variants WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    conn.close()
    if not cv_variant:
        return "no CV variant for this job", 404

    font = _font_choice()
    pdf = build_short_cv_pdf(
        language=cv_variant["language"], font_family=font["pdf"], data=json.loads(cv_variant["data"]),
        cv_format=_cv_format_choice(),
    )
    buf = io.BytesIO(bytes(pdf.output()))
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name=_job_cv_filename(dict(job), "pdf"),
        mimetype="application/pdf",
    )


@app.route("/job/<int:job_id>/download.docx")
def download_docx(job_id):
    conn = get_db()
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    letter = conn.execute(
        "SELECT * FROM letters WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    conn.close()
    if not letter:
        return "no draft letter for this job", 404

    from docx import Document

    from letters.document_style import build_docx_footer, build_docx_header, docx_add_bullet, render_text_blocks

    font = _font_choice()
    language = letter["language"] or detect_language(letter["final_text"] or letter["draft"] or "")
    subject = f"Re: {job['title']} ({job['company']})"
    # Textarea edits from the dashboard submit with \r\n line endings, which
    # wouldn't match the "\n\n" paragraph-break/bullet-line checks below --
    # normalize before splitting, not just for freshly AI-drafted text.
    text = (letter["final_text"] or letter["draft"] or "").replace("\r\n", "\n").replace("\r", "\n")

    doc = Document()
    doc.styles["Normal"].font.name = font["docx"]
    build_docx_header(doc.sections[0], language, subject, font["docx"])
    build_docx_footer(doc.sections[0], font["docx"])
    render_text_blocks(
        text,
        add_paragraph=lambda t: doc.add_paragraph(t),
        add_bullet=lambda t: docx_add_bullet(doc, t, font["docx"]),
    )

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name=_letter_filename(dict(job), "docx"),
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


@app.route("/job/<int:job_id>/download.pdf")
def download_pdf(job_id):
    conn = get_db()
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    letter = conn.execute(
        "SELECT * FROM letters WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    conn.close()
    if not letter:
        return "no draft letter for this job", 404

    from fpdf.enums import XPos, YPos

    from letters.document_style import make_letterhead_pdf, pdf_add_bullet, render_text_blocks

    font = _font_choice()
    language = letter["language"] or detect_language(letter["final_text"] or letter["draft"] or "")
    # Textarea edits from the dashboard submit with \r\n line endings, which
    # wouldn't match the "\n\n" paragraph-break/bullet-line checks below --
    # normalize before splitting, not just for freshly AI-drafted text.
    text = (letter["final_text"] or letter["draft"] or "").replace("\r\n", "\n").replace("\r", "\n")
    # Core PDF fonts only support cp1252 -- replace characters that don't fit
    # (e.g. a single non-Latin name) instead of crashing on one stray character.
    safe_text = text.encode("cp1252", "replace").decode("cp1252")
    subject = f"Re: {job['title']} ({job['company']})".encode("cp1252", "replace").decode("cp1252")

    pdf = make_letterhead_pdf(font["pdf"], language, subject)
    pdf.add_page()

    def add_paragraph(t: str) -> None:
        pdf.set_font(font["pdf"], size=11)
        pdf.set_text_color(0, 0, 0)
        pdf.multi_cell(0, 6, t, align="L", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.ln(4)

    def add_bullet(t: str) -> None:
        pdf.set_text_color(0, 0, 0)
        pdf_add_bullet(pdf, t, font["pdf"], size=11, line_height=6)
        pdf.ln(2)

    render_text_blocks(safe_text, add_paragraph, add_bullet)

    buf = io.BytesIO(bytes(pdf.output()))
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name=_letter_filename(dict(job), "pdf"),
        mimetype="application/pdf",
    )


# Which rejected_stage a reject click maps to, based on the job's status right
# before the reject -- pending_approval/sent/interview are explicit funnel
# points, anything else (letter_drafted/reviewed) falls back to "review" like
# before. "applied"/"interview" are the employer saying no post-send, as
# opposed to "approval"/"review" which are Wychert deciding not to pursue it.
def _approve(job: dict):
    """Approve = fetch the job text now (one request to the employer's site),
    then leave the letter to approval_worker.py. Without the text there is
    no letter: the job waits as 'needs_text' for you to paste it."""
    text, problem = fetch_posting(job, load_config())
    conn = get_db()
    if text:
        conn.execute("UPDATE jobs SET status = 'approved', description = ? WHERE id = ?", (text, job["id"]))
    else:
        conn.execute("UPDATE jobs SET status = 'needs_text' WHERE id = ?", (job["id"],))
    conn.commit()
    conn.close()
    if text:
        if request.form.get("return_qs", "").strip():
            return redirect(f"{url_for('index')}?{request.form['return_qs'].strip()}")
        return redirect(url_for("job_detail", job_id=job["id"], approved=1))
    return redirect(url_for("job_detail", job_id=job["id"], text_problem=problem) + "#posting")


@app.route("/job/<int:job_id>/posting_text", methods=["POST"])
def save_posting_text(job_id):
    """Job text pasted by you, for a posting it couldn't be fetched for."""
    text = request.form.get("posting_text", "").replace("\r\n", "\n").strip()
    if not usable(text):
        return redirect(url_for("job_detail", job_id=job_id, text_problem="that's too short to be the job text -- paste the whole posting") + "#posting")
    conn = get_db()
    job = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not job:
        conn.close()
        return "no such job", 404
    # Pasting it for a job still waiting for review approves it as well.
    new_status = "approved" if job["status"] in ("needs_text", "pending_approval") else job["status"]
    conn.execute("UPDATE jobs SET description = ?, status = ? WHERE id = ?", (text, new_status, job_id))
    conn.commit()
    conn.close()
    return redirect(url_for("job_detail", job_id=job_id, approved=1 if new_status == "approved" else None, text_saved=1))


REJECT_STAGE_BY_STATUS = {"pending_approval": "approval", "needs_text": "approval", "sent": "applied", "interview": "interview"}


@app.route("/job/<int:job_id>/status", methods=["POST"])
def update_status(job_id):
    # Only updates the status in the database. Doesn't send/post anything --
    # actually sending the application is done by you, outside this dashboard.
    new_status = request.form["status"]
    if new_status not in ("sent", "rejected", "approved", "interview"):
        return "invalid status", 400
    conn = get_db()
    if new_status == "approved":
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        conn.close()
        if job and job["closed_at"]:
            # A letter for a posting that's gone helps nobody, and costs an AI call.
            return redirect(url_for("job_detail", job_id=job_id, closed_notice=1))
        if job:
            return _approve(dict(job))
    if new_status == "rejected":
        current = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
        stage = REJECT_STAGE_BY_STATUS.get(current["status"] if current else None, "review")
        reason = request.form.get("reason", "").strip() or "Rejected via dashboard"
        conn.execute(
            "UPDATE jobs SET status = ?, rejected_at = CURRENT_TIMESTAMP, "
            "rejected_stage = ?, rejected_reason = ? WHERE id = ?",
            (new_status, stage, reason, job_id),
        )
    elif new_status == "sent":
        conn.execute("UPDATE jobs SET status = ?, sent_at = CURRENT_TIMESTAMP WHERE id = ?", (new_status, job_id))
    else:
        conn.execute("UPDATE jobs SET status = ? WHERE id = ?", (new_status, job_id))
    conn.commit()
    conn.close()
    # Inline status changes from the jobs list (index.html) carry the current
    # filters/page along as a raw query string so the redirect lands back on
    # the same filtered view instead of resetting to an unfiltered page 1.
    if request.form.get("return_to") == "job":
        return redirect(url_for("job_detail", job_id=job_id))
    return_qs = request.form.get("return_qs", "").strip()
    if return_qs:
        return redirect(f"{url_for('index')}?{return_qs}")
    return redirect(url_for("index"))


@app.route("/jobs/bulk_reject", methods=["POST"])
def bulk_reject():
    # Scoped to the Needs review list on purpose -- the checkboxes that
    # submit here only ever appear on the pending_approval filtered view
    # (see index.html), and the WHERE clause re-enforces that server-side
    # rather than trusting the posted IDs' current status: a job that's
    # since moved on (e.g. approved from another tab/Telegram in between)
    # is silently skipped instead of being rejected out from under that.
    job_ids = [int(i) for i in request.form.getlist("job_ids") if i.isdigit()]
    reason = request.form.get("reason", "").strip() or "Rejected via dashboard (bulk)"
    if job_ids:
        conn = get_db()
        placeholders = ",".join("?" for _ in job_ids)
        conn.execute(
            f"UPDATE jobs SET status = 'rejected', rejected_at = CURRENT_TIMESTAMP, "
            f"rejected_stage = 'approval', rejected_reason = ? "
            f"WHERE id IN ({placeholders}) AND status = 'pending_approval'",
            [reason, *job_ids],
        )
        conn.commit()
        conn.close()
    return_qs = request.form.get("return_qs", "").strip()
    if return_qs:
        return redirect(f"{url_for('index')}?{return_qs}")
    return redirect(url_for("index"))


def _cv_filename(extension: str, variant: str) -> str:
    name = _clean_filename_part(SENDER["name"])
    suffix = " (Short)" if variant == "short" else ""
    return f"CV - {name}{suffix}.{extension}"


def _settings_context(**overrides) -> dict:
    profile = load_profile()
    conn = get_db()
    sidebar_counts = _sidebar_counts(conn)
    conn.close()
    context = {
        "search": settings_store.search_form_values(profile),
        "sender": {field: (profile.get("sender") or {}).get(field, "") for field in settings_store.SENDER_FIELDS},
        "letters": settings_store.letter_form_values(),
        "projects": settings_store.project_form_values(),
        "style": settings_store.style_form_values(profile),
        "style_choices": {
            "language": letter_style.LANGUAGE_CHOICES,
            "tone": letter_style.TONE_CHOICES,
            "layout": letter_style.LAYOUT_CHOICES,
            "layout_skeletons": letter_style.LAYOUT_SKELETONS,
            "cv_format": letter_style.CV_FORMAT_CHOICES,
            "cv_format_notes": letter_style.CV_FORMAT_NOTES,
            "length": letter_style.LENGTH_RANGE,
        },
        "ai": settings_store.ai_form_values(),
        "ai_providers": llm.PROVIDERS,
        "anthropic_models": llm.ANTHROPIC_MODELS,
        "letter_cost": settings_store.letter_cost_estimate(),
        "ai_check": None,
        "telegram": settings_store.telegram_form_values(),
        "telegram_check": None,
        "errors": {},
        "preview": None,
        "saved": request.args.get("saved"),
        "dry_run": DRY_RUN,
        "sidebar_counts": sidebar_counts,
    }
    context.update(overrides)
    return context


def _render_settings(**overrides):
    return render_template("settings.html", **_settings_context(**overrides))


def _check_ai(values: dict) -> dict:
    """Runs llm.check_connection() against settings as entered, before
    they're saved: applied to this process for the duration only."""
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        return {"ok": True, "message": llm.check_connection()}
    except llm.ConnectionCheckError as exc:
        return {"ok": False, "message": str(exc)}
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _ai_form_shown(form: dict) -> dict:
    # The form never contains a stored key, so re-rendering it after an
    # error or a test keeps the browser's copy of the fields minus the keys.
    return {**settings_store.ai_form_values(), **{k: v for k, v in form.items() if not k.endswith("_api_key")}}


def _telegram_check(form: dict, values: dict) -> dict:
    token = values.get("TELEGRAM_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if form.get("action") == "find_chat":
        return settings_store.find_telegram_chats(token)
    return settings_store.check_telegram(token, values["TELEGRAM_CHAT_ID"])


def _apply_sender(sender: dict) -> None:
    settings_store.save_sender(sender)
    # The letter modules read the sender once at import; update them in
    # place so this running dashboard uses the new details straight away.
    SENDER.update(sender)
    for module in (letters.generator, letters.cv_tailor, letters.interview_prep):
        module.SENDER_NAME = sender["name"]


def _save_env_values(values: dict) -> None:
    settings_store.save_env(values)
    os.environ.update(values)  # this dashboard uses them right away; the timers' runs read .env


def _loopback_only():
    # Settings rewrite profile.yaml and the letter material -- reachable only
    # from this machine itself (an SSH tunnel arrives as loopback too), even
    # if DASHBOARD_HOST exposes the rest of the dashboard on the network.
    if request.remote_addr not in LOOPBACK_ADDRS:
        return "Settings can only be changed from this machine itself.", 403
    return None


@app.route("/settings")
def settings():
    return _render_settings()


@app.route("/settings/search", methods=["POST"])
def save_search_settings():
    if refused := _loopback_only():
        return refused
    form = request.form.to_dict()
    try:
        values = settings_store.parse_search_form(form)
    except settings_store.SettingsError as exc:
        return _render_settings(search=form, errors=exc.errors), 400

    current = load_config()
    if request.form.get("action") == "preview":
        proposed = {**current, **settings_store.apply_search_values(load_profile(), values)}
        conn = get_db()
        result = settings_store.preview(conn, current, proposed)
        conn.close()
        return _render_settings(search=form, preview=result)

    settings_store.save_search_values(values)
    conn = get_db()
    moved = rescore_open_jobs(conn, load_config())
    conn.close()
    return redirect(url_for("settings", saved="search", up=moved["moved_up"], down=moved["moved_down"]))


@app.route("/settings/sender", methods=["POST"])
def save_sender_settings():
    if refused := _loopback_only():
        return refused
    form = request.form.to_dict()
    try:
        sender = settings_store.parse_sender_form(form)
    except settings_store.SettingsError as exc:
        return _render_settings(sender=form, errors=exc.errors), 400
    _apply_sender(sender)
    return redirect(url_for("settings", saved="sender"))


@app.route("/settings/style", methods=["POST"])
def save_style_settings():
    if refused := _loopback_only():
        return refused
    try:
        values = settings_store.parse_style_form(request.form)
    except settings_store.SettingsError as exc:
        return _render_settings(style=request.form.to_dict(), errors=exc.errors), 400
    settings_store.save_style(values)
    # The letter writer reads these from profile.yaml for every letter, so
    # nothing else needs updating in this process.
    return redirect(url_for("settings", saved="style") + "#style")


@app.route("/settings/letters", methods=["POST"])
def save_letter_settings():
    if refused := _loopback_only():
        return refused
    form = request.form.to_dict()
    try:
        values = settings_store.parse_letter_form(form)
    except settings_store.SettingsError as exc:
        return _render_settings(letters=form, errors=exc.errors), 400
    settings_store.save_letter_material(values)
    return redirect(url_for("settings", saved="letters"))


@app.route("/settings/projects", methods=["POST"])
def save_project_settings():
    if refused := _loopback_only():
        return refused
    try:
        projects, _ = settings_store.parse_projects_form(request.form)
    except settings_store.SettingsError as exc:
        return _render_settings(projects=exc.entered, errors=exc.errors), 400
    settings_store.save_projects(projects)
    return redirect(url_for("settings", saved="projects", count=len(projects)) + "#projects")


@app.route("/settings/ai", methods=["POST"])
def save_ai_settings():
    if refused := _loopback_only():
        return refused
    form = request.form.to_dict()
    shown = _ai_form_shown(form)
    try:
        values = settings_store.parse_ai_form(form)
    except settings_store.SettingsError as exc:
        return _render_settings(ai=shown, errors=exc.errors), 400
    if form.get("action") == "test":
        return _render_settings(ai=shown, ai_check=_check_ai(values))
    _save_env_values(values)
    return redirect(url_for("settings", saved="ai") + "#ai")


@app.route("/settings/telegram", methods=["POST"])
def save_telegram_settings():
    if refused := _loopback_only():
        return refused
    form = request.form.to_dict()
    shown = {**settings_store.telegram_form_values(), "chat_id": form.get("telegram_chat_id", "")}
    try:
        values = settings_store.parse_telegram_form(form)
    except settings_store.SettingsError as exc:
        return _render_settings(telegram=shown, errors=exc.errors), 400
    if form.get("action") in ("test", "find_chat"):
        return _render_settings(telegram=shown, telegram_check=_telegram_check(form, values))
    _save_env_values(values)
    return redirect(url_for("settings", saved="telegram") + "#telegram")


# --- first-run setup --------------------------------------------------------
# The same forms as /settings, one at a time. Each step saves through the
# same settings_store functions, so setup and Settings can't drift apart.

def _render_setup(step: str, status: int = 200, **overrides):
    context = _settings_context(**overrides)
    context.update(step=step, steps=SETUP_STEPS, step_number=SETUP_STEPS.index(step) + 1,
                   created_files=FIRST_RUN_CREATED, scrape_live=os.environ.get("SCRAPE_LIVE", "false").lower() == "true")
    return render_template("setup.html", **context), status


def _next_step(step: str):
    return redirect(url_for("setup", step=SETUP_STEPS[SETUP_STEPS.index(step) + 1]))


@app.route("/setup")
@app.route("/setup/<step>", methods=["GET", "POST"])
def setup(step: str = SETUP_STEPS[0]):
    if step not in SETUP_STEPS:
        return redirect(url_for("setup"))
    if request.method == "GET":
        return _render_setup(step)
    if refused := _loopback_only():
        return refused

    form = request.form.to_dict()
    if form.get("action") == "skip_step":
        return _next_step(step)
    try:
        if step == "details":
            _apply_sender(settings_store.parse_sender_form(form))
        elif step == "search":
            settings_store.save_search_values(settings_store.parse_search_form(form))
            conn = get_db()
            rescore_open_jobs(conn, load_config())
            conn.close()
        elif step == "cv":
            letter_values = settings_store.parse_letter_form(form)
            try:
                projects, _ = settings_store.parse_projects_form(request.form)
            except settings_store.SettingsError as exc:
                return _render_setup(step, status=400, errors=exc.errors, letters=form, projects=exc.entered)
            settings_store.save_letter_material(letter_values)
            settings_store.save_projects(projects)
        elif step == "ai":
            values = settings_store.parse_ai_form(form)
            if form.get("action") == "test":
                return _render_setup(step, ai=_ai_form_shown(form), ai_check=_check_ai(values))
            _save_env_values(values)
        elif step == "telegram":
            values = settings_store.parse_telegram_form(form)
            shown = {**settings_store.telegram_form_values(), "chat_id": form.get("telegram_chat_id", "")}
            if form.get("action") in ("test", "find_chat"):
                return _render_setup(step, telegram=shown, telegram_check=_telegram_check(form, values))
            _save_env_values(values)
    except settings_store.SettingsError as exc:
        shown = {
            "details": ("sender", form),
            "search": ("search", form),
            "cv": ("letters", form),
            "ai": ("ai", _ai_form_shown(form)),
            "telegram": ("telegram", {**settings_store.telegram_form_values(), "chat_id": form.get("telegram_chat_id", "")}),
        }.get(step)
        overrides = {shown[0]: shown[1]} if shown else {}
        return _render_setup(step, status=400, errors=exc.errors, **overrides)
    return _next_step(step)


@app.route("/setup/skip")
def setup_skip():
    response = redirect(url_for("index"))
    response.set_cookie(SETUP_SKIP_COOKIE, "1", max_age=60 * 60 * 24 * 30, samesite="Lax")
    return response


@app.route("/health")
def health():
    conn = get_db()
    report = health_report(conn, load_config())
    sidebar_counts = _sidebar_counts(conn)
    conn.close()
    return render_template("health.html", h=report, sidebar_counts=sidebar_counts)


@app.context_processor
def _cv_format_globals():
    return {
        "cv_format_choices": letter_style.CV_FORMAT_CHOICES,
        "saved_cv_format": lambda: letter_style.load_style()["cv_format"],
    }


def _cv_format_choice() -> str | None:
    """?format= overrides the CV format saved in Settings for one download."""
    chosen = request.args.get("format")
    return chosen if chosen in CV_FORMATS else None


@app.route("/cv")
def cv():
    conn = get_db()
    sidebar_counts = _sidebar_counts(conn)
    conn.close()
    variant = request.args.get("variant", "long")
    has_dutch_cv = CV_SHORT_PATH_NL.exists() if variant == "short" else CV_PATH_NL.exists()
    return render_template(
        "cv.html",
        font_options=FONT_OPTIONS,
        selected_font=request.args.get("font", DEFAULT_FONT),
        selected_lang=request.args.get("lang", "en"),
        selected_variant=variant,
        has_dutch_cv=has_dutch_cv,
        sidebar_counts=sidebar_counts,
    )


@app.route("/cv/download.docx")
def cv_download_docx():
    font = _font_choice()
    language = request.args.get("lang", "en")
    variant = request.args.get("variant", "long")

    doc = (
        build_short_cv_docx(language=language, font_name=font["docx"], cv_format=_cv_format_choice())
        if variant == "short"
        else build_cv_docx(language=language, font_name=font["docx"])
    )
    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name=_cv_filename("docx", variant),
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


@app.route("/cv/download.pdf")
def cv_download_pdf():
    font = _font_choice()
    language = request.args.get("lang", "en")
    variant = request.args.get("variant", "long")

    pdf = (
        build_short_cv_pdf(language=language, font_family=font["pdf"], cv_format=_cv_format_choice())
        if variant == "short"
        else build_cv_pdf(language=language, font_family=font["pdf"])
    )
    buf = io.BytesIO(bytes(pdf.output()))
    buf.seek(0)
    return send_file(
        buf,
        # ?inline=1 opens it in the browser tab (Settings' format previews).
        as_attachment=request.args.get("inline") != "1",
        download_name=_cv_filename("pdf", variant),
        mimetype="application/pdf",
    )


if __name__ == "__main__":
    # debug=True runs the Werkzeug interactive debugger, which executes
    # arbitrary Python for anyone who can reach an error page -- fine on
    # 127.0.0.1 (only this machine can reach it), a real risk the moment
    # DASHBOARD_HOST is set to 0.0.0.0 to reach this from another device.
    # Reach a headless Pi over SSH port-forwarding instead of exposing it:
    #   ssh -L 5000:localhost:5000 pi@raspberrypi.local
    #   then open http://localhost:5000 on your laptop
    app.run(
        debug=os.environ.get("FLASK_DEBUG") == "1",
        host=os.environ.get("DASHBOARD_HOST", "127.0.0.1"),
        port=5000,
    )
