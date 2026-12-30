import json
import os
import re
import sqlite3
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

from db.migrations import ensure_columns
from db.runs import finish_run, start_run
from matching.scorer import load_config, score_jobs
from notify.telegram_bot import build_approval_request_text, send_approval_request, send_message
from scrapers.company_pages import parse_company_page
from scrapers.indeed_scraper import parse_search_results as parse_indeed
from scrapers.linkedin_scraper import parse_search_results as parse_linkedin
from scrapers.ashby_scraper import fetch_live_search as fetch_ashby
from scrapers.avature_scraper import fetch_live_search as fetch_avature
from scrapers.brassring_scraper import fetch_live_search as fetch_brassring
from scrapers.deel_scraper import fetch_live_search as fetch_deel
from scrapers.dropr_scraper import fetch_live_search as fetch_dropr
from scrapers.eightfold_scraper import fetch_live_search as fetch_eightfold
from scrapers.getnoticed_scraper import fetch_live_search as fetch_getnoticed
from scrapers.google_scraper import fetch_live_search as fetch_google
from scrapers.greenhouse_scraper import fetch_live_search as fetch_greenhouse
from scrapers.homerun_scraper import fetch_live_search as fetch_homerun
from scrapers.join_scraper import fetch_live_search as fetch_join
from scrapers.jobylon_scraper import fetch_live_search as fetch_jobylon
from scrapers.lever_scraper import fetch_live_search as fetch_lever
from scrapers.mollie_scraper import fetch_live_search as fetch_mollie
from scrapers.personio_scraper import fetch_live_search as fetch_personio
from scrapers.oracle_scraper import fetch_live_search as fetch_oracle
from scrapers.phenom_scraper import fetch_live_search as fetch_phenom
from scrapers.radancy_scraper import fetch_live_search as fetch_radancy
from scrapers.recruitee_scraper import fetch_live_search as fetch_recruitee
from scrapers.sitemap_scraper import fetch_job_index as fetch_sitemap_index
from scrapers.sitemap_scraper import fetch_new_jobs as fetch_sitemap_jobs
from scrapers.smartrecruiters_scraper import fetch_live_search as fetch_smartrecruiters
from scrapers.successfactors_scraper import fetch_live_search as fetch_successfactors
from scrapers.teamtailor_scraper import fetch_live_search as fetch_teamtailor
from scrapers.tsf_scraper import fetch_live_search as fetch_tsf
from scrapers.uwv_scraper import fetch_live_search as fetch_uwv
from scrapers.vodafoneziggo_scraper import fetch_live_search as fetch_vodafoneziggo
from scrapers.wba_scraper import fetch_live_search as fetch_wba
from scrapers.werkenvoornederland_scraper import fetch_live_search as fetch_wvn
from scrapers.workable_scraper import fetch_live_search as fetch_workable
from scrapers.workday_scraper import fetch_live_search as fetch_workday
from scrapers.workday_scraper import parse_search_results as parse_workday

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("JOB_RADAR_DB_PATH", ROOT / "db" / "job_radar.db"))
SCHEMA_PATH = ROOT / "db" / "schema.sql"
SAMPLE_DIR = ROOT / "tests" / "sample_data"


# Reset at the start of scrape() -- module-level rather than a return value
# threaded through every scrape_*_live function, so _safe_fetch can record
# from deep inside any of them without every caller having to plumb a
# result object through. One process per scrape cycle (this script exits
# when run() returns), so nothing carries over between cycles.
SCRAPE_FAILURES: list[str] = []
# Every _safe_fetch label is "{platform}:{company_name}[:{keyword}[:...]]"
# (true across all 17 scrape_*_live functions) -- company name is always
# the second colon-separated segment, so a successful call's label tells us
# which company we just confirmed we can still reach. Used by
# close_missing/push_to_hub: only companies we actually heard back from
# this cycle are safe to draw closing/coverage conclusions about.
SCRAPE_SUCCESSES: set[str] = set()
# Companies where at least one call failed this cycle. A company with 24
# Workday keywords used to count as "reached" as soon as one of them got
# through, and close_missing then closed every job only the other 23 would
# have found (2026-11: Nike down to 20 open jobs of ~1900 while Workday
# answered most calls with 429). Only a company with no failures at all is
# safe to draw closing/coverage conclusions about -- see _fully_scraped().
SCRAPE_FAILED_COMPANIES: set[str] = set()
# The exception of the most recent failed _safe_fetch call, so a platform
# loop can react to it (e.g. stop on a 429) without _safe_fetch changing shape.
LAST_FETCH_ERROR: Exception | None = None
# Workday is scraped a few keywords per cycle (see scrape_workday_live), so a
# single cycle never covers a Workday company completely. Those companies
# are kept out of the generic "fully scraped this cycle" set, and only come
# back in (WORKDAY_SWEEP_DONE, company -> start of its sweep) on the cycle
# where their last keyword got through.
WORKDAY_COMPANIES: set[str] = set()
WORKDAY_SWEEP_DONE: dict[str, str] = {}
# Companies parked as `ats: "unknown"` in companies.yaml have no scraper, so
# nothing of theirs can still be confirmed open -- whatever they had open
# when they were parked would otherwise stay open here and active on the Hub
# forever. Counted as fully covered with nothing found, so it all closes.
PARKED_COMPANIES: set[str] = set()


def _company_from_label(label: str) -> str:
    parts = label.split(":")
    return parts[1] if len(parts) > 1 else parts[0]


def _fully_scraped(cycle_start: str = "") -> dict[str, str]:
    # company -> cutoff: jobs not seen since the cutoff are gone. Normally
    # the start of this cycle; for a Workday company, the start of the sweep
    # through all keywords that just completed.
    done = {
        company: cycle_start
        for company in SCRAPE_SUCCESSES - SCRAPE_FAILED_COMPANIES - WORKDAY_COMPANIES
    }
    done.update(WORKDAY_SWEEP_DONE)
    done.update({company: cycle_start for company in PARKED_COMPANIES})
    return done


def _is_rate_limited(exc: Exception | None) -> bool:
    response = getattr(exc, "response", None)
    return response is not None and response.status_code == 429


def _safe_fetch(label: str, fn, **kwargs):
    # A single slow/temporarily unreachable ATS host must never crash the whole
    # scrape cycle -- a timeout on one company/keyword combination used to take
    # down the entire run (see the Nike Workday incident, 15:00 run). Skip just
    # that one combination instead of dragging the rest of the ~20 platforms
    # down with it.
    #
    # Originally only caught RequestException -- but a career site changing
    # its JSON/HTML shape raises KeyError/AttributeError/IndexError (e.g.
    # BeautifulSoup returning None), not a RequestException, and those went
    # uncaught: the run died and every company after the broken one in that
    # platform's loop went unscraped that cycle. Catch broadly at this same
    # isolation boundary instead.
    global LAST_FETCH_ERROR
    try:
        result = fn(**kwargs)
        SCRAPE_SUCCESSES.add(_company_from_label(label))
        return result
    except requests.exceptions.RequestException as exc:
        LAST_FETCH_ERROR = exc
        SCRAPE_FAILED_COMPANIES.add(_company_from_label(label))
        SCRAPE_FAILURES.append(f"{label}: network error: {exc}")
        print(f"[scrape] {label} skipped due to a network error: {exc}")
        return None
    except Exception as exc:
        LAST_FETCH_ERROR = exc
        SCRAPE_FAILED_COMPANIES.add(_company_from_label(label))
        tb = traceback.format_exc(limit=3)
        SCRAPE_FAILURES.append(f"{label}: {tb}")
        print(f"[scrape] {label} skipped due to an unexpected error:\n{tb}")
        return None


# How long a connection waits for another process's write to finish before
# giving up with "database is locked" (SQLite's default is 5s). The
# dashboard, this scheduler and approval_worker.py all write to one file.
DB_BUSY_TIMEOUT_SECONDS = 30
# store_jobs commits per batch, so a big cycle (30k+ jobs, ~25s of writing
# on the Pi's SD card) never holds the write lock for more than ~1s at a
# time -- a click in the dashboard used to fail while it ran.
STORE_BATCH_SIZE = 500


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=DB_BUSY_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_PATH.read_text())
    ensure_columns(conn)
    return conn


# Workday sits behind Cloudflare, which since mid-November 2026 answers a
# tenant that gets too many calls with a bot challenge (429, cf-mitigated:
# challenge) -- 25 companies x 24 keywords every 3 hours got almost every
# tenant flagged. A low, steady volume does get through (Philips answered
# 2 calls fine while Nike was still challenged). So: only a few keywords per
# company per cycle, round-robin across companies with a pause between
# calls, continuing where the previous cycle stopped. A full sweep through
# all keywords takes len(keywords) / WORKDAY_KEYWORDS_PER_CYCLE cycles
# (24 / 2 = 12 cycles, ~1.5 days). A company that gets challenged anyway is
# left alone for WORKDAY_PAUSE_HOURS, so its score can cool off.
WORKDAY_DELAY_SECONDS = 1.5
WORKDAY_KEYWORDS_PER_CYCLE = 2
WORKDAY_PAUSE_HOURS = 24


def _load_state(conn: sqlite3.Connection, key: str) -> dict:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else {}


def _save_state(conn: sqlite3.Connection, key: str, value: dict) -> None:
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(value, sort_keys=True)),
    )
    conn.commit()


def scrape_workday_live(config: dict, conn: sqlite3.Connection, cycle_start: str) -> list[dict]:
    # Workday's searchText apparently does AND-matching across all the words
    # together, so looking up all keywords at once returns almost nothing.
    # Searching per keyword and deduping on external_id works well (tested:
    # PVH -> "director digital" immediately found Amsterdam roles).
    jobs_by_key: dict[tuple[str, str], dict] = {}
    keywords = config["keywords"]
    companies = [c for c in config["companies"] if c.get("ats") == "workday"]
    WORKDAY_COMPANIES.update(c["name"] for c in companies)

    # Per company: "next" keyword index, "sweep_start" (cycle_start of the
    # cycle the current sweep began in, so every job seen during the sweep
    # has last_seen_at >= it) and an optional "pause_until".
    saved = _load_state(conn, "workday_rotation")
    state = {
        c["name"]: saved.get(c["name"], {"next": 0, "sweep_start": cycle_start})
        for c in companies
    }
    now = datetime.now(timezone.utc)
    active = [
        c for c in companies
        if datetime.fromisoformat(state[c["name"]].get("pause_until", "1970-01-01T00:00:00+00:00")) <= now
    ]

    for _ in range(WORKDAY_KEYWORDS_PER_CYCLE):
        for company in list(active):
            st = state[company["name"]]
            if st["next"] >= len(keywords):
                active.remove(company)
                continue
            keyword = keywords[st["next"]]
            time.sleep(WORKDAY_DELAY_SECONDS)
            data = _safe_fetch(
                f"workday:{company['name']}:{keyword}",
                fetch_workday,
                host=company["workday_host"], site=company["workday_site"], search_text=keyword,
            )
            if data is None:
                # Stop with this company for this cycle; the same keyword is
                # retried next time, so a sweep only completes once every
                # keyword actually got through. On a challenge, back off.
                if _is_rate_limited(LAST_FETCH_ERROR):
                    st["pause_until"] = (now + timedelta(hours=WORKDAY_PAUSE_HOURS)).isoformat()
                active.remove(company)
                continue
            # parse_workday is the one place in this file where parsing
            # happens outside the _safe_fetch call itself (every other
            # scrape_*_live function's fetch_xxx already returns parsed job
            # dicts) -- wrap it the same way, a malformed response here must
            # not be any less protected than a network error above.
            parsed = _safe_fetch(
                f"workday:{company['name']}:{keyword}:parse",
                lambda data=data: list(parse_workday(
                    data, host=company["workday_host"], site=company["workday_site"], source=company["name"]
                )),
            )
            if parsed is None:
                active.remove(company)
                continue
            for job in parsed:
                jobs_by_key[(job["source"], job["external_id"])] = job
            st["next"] += 1
            st.pop("pause_until", None)

    for name, st in state.items():
        if st["next"] >= len(keywords):
            WORKDAY_SWEEP_DONE[name] = st["sweep_start"]
            state[name] = {"next": 0, "sweep_start": cycle_start}
    _save_state(conn, "workday_rotation", state)

    return list(jobs_by_key.values())


def scrape_successfactors_live(config: dict) -> list[dict]:
    jobs_by_key: dict[tuple[str, str], dict] = {}

    for company in config["companies"]:
        base_url = company.get("successfactors_base_url")
        if not base_url:
            continue
        for keyword in config["keywords"]:
            jobs = _safe_fetch(
                f"successfactors:{company['name']}:{keyword}",
                fetch_successfactors, base_url=base_url, source=company["name"], keywords=keyword,
            )
            for job in jobs or []:
                jobs_by_key[(job["source"], job["external_id"])] = job

    return list(jobs_by_key.values())


def scrape_radancy_live(config: dict) -> list[dict]:
    jobs_by_key: dict[tuple[str, str], dict] = {}

    for company in config["companies"]:
        base_url = company.get("radancy_base_url")
        if not base_url:
            continue
        # Some tenants (Citi) silently ignore the l=<location> search param
        # and require a tenant-specific pre-filtered location page instead --
        # fetched once (already scoped, no k/l params), not per-keyword.
        radancy_path = company.get("radancy_path")
        if radancy_path:
            jobs = _safe_fetch(
                f"radancy:{company['name']}:{radancy_path}",
                fetch_radancy, base_url=base_url, source=company["name"], path=radancy_path,
            )
            for job in jobs or []:
                jobs_by_key[(job["source"], job["external_id"])] = job
            continue
        for keyword in config["keywords"]:
            jobs = _safe_fetch(
                f"radancy:{company['name']}:{keyword}",
                fetch_radancy, base_url=base_url, source=company["name"], keywords=keyword, location="Netherlands",
            )
            for job in jobs or []:
                jobs_by_key[(job["source"], job["external_id"])] = job

    return list(jobs_by_key.values())


def scrape_dropr_live(config: dict) -> list[dict]:
    jobs_by_key: dict[tuple[str, str], dict] = {}

    for company in config["companies"]:
        base_url = company.get("dropr_base_url")
        if not base_url:
            continue
        for keyword in config["keywords"]:
            jobs = _safe_fetch(
                f"dropr:{company['name']}:{keyword}",
                fetch_dropr, base_url=base_url, source=company["name"], keywords=keyword,
            )
            for job in jobs or []:
                jobs_by_key[(job["source"], job["external_id"])] = job

    return list(jobs_by_key.values())


def scrape_google_live(config: dict) -> list[dict]:
    jobs_by_key: dict[tuple[str, str], dict] = {}

    for company in config["companies"]:
        if company.get("ats") != "google":
            continue
        for keyword in config["keywords"]:
            jobs = _safe_fetch(
                f"google:{company['name']}:{keyword}",
                fetch_google, source=company["name"], keywords=keyword, location="Netherlands",
            )
            for job in jobs or []:
                jobs_by_key[(job["source"], job["external_id"])] = job

    return list(jobs_by_key.values())


def scrape_smartrecruiters_live(config: dict) -> list[dict]:
    jobs_by_key: dict[tuple[str, str], dict] = {}

    for company in config["companies"]:
        company_id = company.get("smartrecruiters_company_id")
        if not company_id:
            continue
        for keyword in config["keywords"]:
            jobs = _safe_fetch(
                f"smartrecruiters:{company['name']}:{keyword}",
                fetch_smartrecruiters, company_id=company_id, source=company["name"], keywords=keyword,
            )
            for job in jobs or []:
                jobs_by_key[(job["source"], job["external_id"])] = job

    return list(jobs_by_key.values())


def scrape_oracle_live(config: dict) -> list[dict]:
    jobs_by_key: dict[tuple[str, str], dict] = {}

    for company in config["companies"]:
        host = company.get("oracle_host")
        site_number = company.get("oracle_site_number")
        if not host or not site_number:
            continue
        for keyword in config["keywords"]:
            jobs = _safe_fetch(
                f"oracle:{company['name']}:{keyword}",
                fetch_oracle, host=host, site_number=site_number, source=company["name"], keyword=keyword,
            )
            for job in jobs or []:
                jobs_by_key[(job["source"], job["external_id"])] = job

    return list(jobs_by_key.values())


# One full listing per company per cycle instead of one search per keyword:
# Netflix (~450 jobs) and HSBC (~1,400) answered the per-keyword bursts --
# up to 10 pages for each of ~24 keywords, back to back -- with 429s nearly
# every cycle. A full listing is fewer calls, covers every open job (scoring
# is local and filters on relevance anyway) and, paced, stays under the limit.
EIGHTFOLD_DELAY_SECONDS = 1.0
EIGHTFOLD_MAX_JOBS = 5000


def scrape_eightfold_live(config: dict) -> list[dict]:
    jobs_by_key: dict[tuple[str, str], dict] = {}

    for company in config["companies"]:
        base_url = company.get("eightfold_base_url")
        domain = company.get("eightfold_domain")
        if not base_url or not domain:
            continue
        jobs = _safe_fetch(
            f"eightfold:{company['name']}",
            fetch_eightfold, base_url=base_url, domain=domain, source=company["name"],
            limit=EIGHTFOLD_MAX_JOBS, delay=EIGHTFOLD_DELAY_SECONDS,
        )
        for job in jobs or []:
            jobs_by_key[(job["source"], job["external_id"])] = job

    return list(jobs_by_key.values())


def scrape_avature_live(config: dict) -> list[dict]:
    jobs_by_key: dict[tuple[str, str], dict] = {}

    for company in config["companies"]:
        base_url = company.get("avature_base_url")
        if not base_url:
            continue
        for keyword in config["keywords"]:
            jobs = _safe_fetch(
                f"avature:{company['name']}:{keyword}",
                fetch_avature, base_url=base_url, source=company["name"], keywords=keyword,
            )
            for job in jobs or []:
                jobs_by_key[(job["source"], job["external_id"])] = job

    return list(jobs_by_key.values())


def scrape_phenom_live(config: dict) -> list[dict]:
    jobs_by_key: dict[tuple[str, str], dict] = {}

    for company in config["companies"]:
        base_url = company.get("phenom_base_url")
        if not base_url:
            continue
        for keyword in config["keywords"]:
            jobs = _safe_fetch(
                f"phenom:{company['name']}:{keyword}",
                fetch_phenom, base_url=base_url, source=company["name"], keywords=keyword,
            )
            for job in jobs or []:
                jobs_by_key[(job["source"], job["external_id"])] = job

    return list(jobs_by_key.values())


def scrape_getnoticed_live(config: dict) -> list[dict]:
    jobs_by_key: dict[tuple[str, str], dict] = {}

    for company in config["companies"]:
        base_url = company.get("getnoticed_base_url")
        if not base_url:
            continue
        for keyword in config["keywords"]:
            jobs = _safe_fetch(
                f"getnoticed:{company['name']}:{keyword}",
                fetch_getnoticed, base_url=base_url, source=company["name"], keywords=keyword,
            )
            for job in jobs or []:
                jobs_by_key[(job["source"], job["external_id"])] = job

    return list(jobs_by_key.values())


def scrape_brassring_live(config: dict) -> list[dict]:
    jobs_by_key: dict[tuple[str, str], dict] = {}

    for company in config["companies"]:
        partner_id = company.get("brassring_partner_id")
        site_id = company.get("brassring_site_id")
        if not partner_id or not site_id:
            continue
        for keyword in config["keywords"]:
            jobs = _safe_fetch(
                f"brassring:{company['name']}:{keyword}",
                fetch_brassring, partner_id=partner_id, site_id=site_id, source=company["name"], keywords=keyword,
            )
            for job in jobs or []:
                jobs_by_key[(job["source"], job["external_id"])] = job

    return list(jobs_by_key.values())


def scrape_deel_live(config: dict) -> list[dict]:
    jobs_by_key: dict[tuple[str, str], dict] = {}

    for company in config["companies"]:
        company_slug = company.get("deel_company_slug")
        if not company_slug:
            continue
        for keyword in config["keywords"]:
            jobs = _safe_fetch(
                f"deel:{company['name']}:{keyword}",
                fetch_deel, company_slug=company_slug, source=company["name"], keywords=keyword,
            )
            for job in jobs or []:
                jobs_by_key[(job["source"], job["external_id"])] = job

    return list(jobs_by_key.values())


def scrape_wba_live(config: dict) -> list[dict]:
    jobs_by_key: dict[tuple[str, str], dict] = {}

    for company in config["companies"]:
        base_url = company.get("wba_base_url")
        if not base_url:
            continue
        for keyword in config["keywords"]:
            jobs = _safe_fetch(
                f"wba:{company['name']}:{keyword}",
                fetch_wba, base_url=base_url, source=company["name"], keywords=keyword,
            )
            for job in jobs or []:
                jobs_by_key[(job["source"], job["external_id"])] = job

    return list(jobs_by_key.values())


def scrape_tsf_live(config: dict) -> list[dict]:
    # TSF doesn't filter by keyword server-side (see tsf_scraper.py) -- every
    # call returns the same full list, so calling it once per company is enough.
    jobs = []

    for company in config["companies"]:
        base_url = company.get("tsf_base_url")
        if not base_url:
            continue
        jobs += _safe_fetch(f"tsf:{company['name']}", fetch_tsf, base_url=base_url, source=company["name"]) or []

    return jobs


def scrape_werkenvoornederland_live(config: dict) -> list[dict]:
    # No relevance-based keyword search (term=employer name finds every job for
    # that employer, not a subset matching our own keywords) -- so just like
    # Greenhouse/UWV: fetch everything per organization, matching/scorer.py
    # filters locally on our keywords.
    jobs = []

    for company in config["companies"]:
        term = company.get("wvn_term")
        if not term:
            continue
        jobs += _safe_fetch(
            f"wvn:{company['name']}",
            fetch_wvn, term=term, source=company["name"], employer_match=company.get("wvn_employer_match"),
        ) or []

    return jobs


# For companies whose ATS blocks us but whose own careers site publishes a
# sitemap with one page per job, each carrying schema.org JobPosting data
# (what Google for Jobs reads) -- e.g. Nike, whose robots.txt says "All
# robots allowed ... just crawl it" while its Workday tenant answers with a
# Cloudflare challenge. The sitemap (1-2 requests) is the complete list of
# open jobs, so it alone confirms which known jobs are still open and which
# are gone; only job pages for new ids get fetched, at most
# SITEMAP_MAX_NEW_PER_CYCLE per company, so a first fill of ~1000 jobs is
# spread over a day or so.
SITEMAP_MAX_NEW_PER_CYCLE = 100
SITEMAP_DELAY_SECONDS = 1.0


def scrape_sitemap_live(config: dict, conn: sqlite3.Connection) -> list[dict]:
    jobs = []
    for company in config["companies"]:
        if not company.get("sitemap_url"):
            continue
        name = company["name"]
        index = _safe_fetch(
            f"sitemap:{name}",
            fetch_sitemap_index,
            sitemap_url=company["sitemap_url"],
            id_regex=company["sitemap_job_id_regex"],
            child_contains=company.get("sitemap_child_contains"),
        )
        if not index:
            # An empty index is treated like a failed fetch: a site that
            # suddenly lists no jobs at all is far more likely broken than
            # hiring-freeze-empty, and closing everything on it would be wrong.
            SCRAPE_FAILED_COMPANIES.add(name)
            continue

        known = {row["external_id"] for row in conn.execute("SELECT external_id FROM jobs WHERE source = ?", (name,))}
        # Already-known jobs only need their last_seen_at moved (store_jobs'
        # upsert touches nothing else on a repeat sighting).
        jobs += [
            {"source": name, "external_id": external_id, "title": None, "company": name,
             "location": None, "url": url, "description": None}
            for external_id, url in index.items() if external_id in known
        ]
        new_jobs, errors = fetch_sitemap_jobs(
            index, known, source=name, max_new=SITEMAP_MAX_NEW_PER_CYCLE, delay=SITEMAP_DELAY_SECONDS,
        )
        jobs += new_jobs
        for error in errors:
            SCRAPE_FAILURES.append(f"sitemap:{name}:page: {error}")
            print(f"[scrape] sitemap:{name} job page skipped: {error}")
        remaining = len(index) - len([i for i in index if i in known]) - len(new_jobs) - len(errors)
        if remaining > 0:
            print(f"[scrape] sitemap:{name}: {remaining} new job page(s) left for the next cycle(s)")
    return jobs


def scrape_no_keyword_platforms_live(config: dict) -> list[dict]:
    # Greenhouse, Jobylon, Homerun, Recruitee, UWV, VodafoneZiggo, Ashby,
    # Mollie, Personio and join.com have no (usable) server-side keyword
    # filter -- each returns the full current job list in one call, so no
    # per-keyword loop is needed (matching/scorer.py filters locally).
    jobs = []

    for company in config["companies"]:
        if company.get("greenhouse_board_token"):
            jobs += _safe_fetch(
                f"greenhouse:{company['name']}",
                fetch_greenhouse, board_token=company["greenhouse_board_token"], source=company["name"],
            ) or []
        if company.get("jobylon_base_url"):
            jobs += _safe_fetch(
                f"jobylon:{company['name']}", fetch_jobylon, base_url=company["jobylon_base_url"], source=company["name"],
            ) or []
        if company.get("homerun_feed_slug"):
            jobs += _safe_fetch(
                f"homerun:{company['name']}", fetch_homerun, feed_slug=company["homerun_feed_slug"], source=company["name"],
            ) or []
        if company.get("recruitee_company_slug"):
            jobs += _safe_fetch(
                f"recruitee:{company['name']}",
                fetch_recruitee, company_slug=company["recruitee_company_slug"], source=company["name"],
            ) or []
        if company.get("ats") == "uwv":
            jobs += _safe_fetch(f"uwv:{company['name']}", fetch_uwv, source=company["name"]) or []
        if company.get("vodafoneziggo_base_url"):
            jobs += _safe_fetch(
                f"vodafoneziggo:{company['name']}",
                fetch_vodafoneziggo, base_url=company["vodafoneziggo_base_url"], source=company["name"],
            ) or []
        if company.get("ashby_board_token"):
            jobs += _safe_fetch(
                f"ashby:{company['name']}",
                fetch_ashby, board_token=company["ashby_board_token"], source=company["name"],
            ) or []
        if company.get("mollie_base_url"):
            jobs += _safe_fetch(
                f"mollie:{company['name']}",
                fetch_mollie, base_url=company["mollie_base_url"], source=company["name"],
            ) or []
        if company.get("personio_handle"):
            jobs += _safe_fetch(
                f"personio:{company['name']}",
                fetch_personio, handle=company["personio_handle"], source=company["name"],
            ) or []
        if company.get("join_handle"):
            jobs += _safe_fetch(
                f"join:{company['name']}",
                fetch_join, handle=company["join_handle"], source=company["name"],
            ) or []
        if company.get("lever_handle"):
            jobs += _safe_fetch(
                f"lever:{company['name']}",
                fetch_lever, handle=company["lever_handle"], source=company["name"],
            ) or []
        if company.get("workable_handle"):
            jobs += _safe_fetch(
                f"workable:{company['name']}",
                fetch_workable, handle=company["workable_handle"], source=company["name"],
            ) or []
        if company.get("teamtailor_handle"):
            jobs += _safe_fetch(
                f"teamtailor:{company['name']}",
                fetch_teamtailor, handle=company["teamtailor_handle"], source=company["name"],
            ) or []

    return jobs


def scrape(scrape_live: bool, config: dict, conn: sqlite3.Connection, cycle_start: str) -> list[dict]:
    if scrape_live:
        # Live scraping is only enabled for companies on platforms with a
        # public JSON/HTML search that needs no login/account (Workday, SAP
        # SuccessFactors, Radancy/TalentBrew, Dropr, Google Careers,
        # SmartRecruiters, Oracle Recruiting Cloud, Eightfold, Avature,
        # Phenom, GetNoticed, BrassRing, Deel, Greenhouse, Jobylon, Homerun,
        # Recruitee). Company pages (still
        # synthetic fixtures), LinkedIn and Indeed stay off until those are
        # tested and approved separately (see CLAUDE.md's hard rules).
        PARKED_COMPANIES.update(c["name"] for c in config["companies"] if c.get("ats") == "unknown")
        return (
            scrape_workday_live(config, conn, cycle_start)
            + scrape_successfactors_live(config)
            + scrape_radancy_live(config)
            + scrape_dropr_live(config)
            + scrape_google_live(config)
            + scrape_smartrecruiters_live(config)
            + scrape_oracle_live(config)
            + scrape_eightfold_live(config)
            + scrape_avature_live(config)
            + scrape_phenom_live(config)
            + scrape_getnoticed_live(config)
            + scrape_brassring_live(config)
            + scrape_deel_live(config)
            + scrape_wba_live(config)
            + scrape_tsf_live(config)
            + scrape_werkenvoornederland_live(config)
            + scrape_no_keyword_platforms_live(config)
            + scrape_sitemap_live(config, conn)
        )

    jobs = []
    jobs += parse_company_page((SAMPLE_DIR / "adidas_sample.html").read_text(), "adidas")
    jobs += parse_company_page((SAMPLE_DIR / "nike_sample.html").read_text(), "nike")
    jobs += parse_linkedin((SAMPLE_DIR / "linkedin_sample.html").read_text())
    jobs += parse_indeed((SAMPLE_DIR / "indeed_sample.html").read_text())
    return jobs


def store_jobs(conn: sqlite3.Connection, jobs: list[dict], cycle_start: str) -> None:
    # Was INSERT OR IGNORE -- a job was written once and never touched again,
    # so nothing ever recorded whether it was still online. Now an upsert:
    # scraped_at (first-seen time) is left alone on a repeat sighting,
    # last_seen_at always moves to this cycle's time, and closed_at clears
    # in the rare case a job reappears after being marked closed.
    for start in range(0, len(jobs), STORE_BATCH_SIZE):
        conn.executemany(
            """
            INSERT INTO jobs (source, external_id, title, company, location, url, description, scraped_at, last_seen_at, posted_at)
            VALUES (:source, :external_id, :title, :company, :location, :url, :description, :cycle_start, :cycle_start, :posted_at)
            ON CONFLICT (source, external_id) DO UPDATE SET
                last_seen_at = excluded.last_seen_at,
                closed_at = NULL,
                posted_at = COALESCE(excluded.posted_at, jobs.posted_at)
            """,
            [{**job, "posted_at": job.get("posted_at"), "cycle_start": cycle_start}
             for job in jobs[start:start + STORE_BATCH_SIZE]],
        )
        conn.commit()


PRUNE_AFTER_DAYS = 30


def prune_filtered(conn: sqlite3.Connection, now: datetime | None = None, days: int = PRUNE_AFTER_DAYS) -> int:
    """Deletes jobs the score filtered out (or an old cycle rejected without a
    stage) once they've been offline for `days` -- nobody ever looked at them,
    and a closed posting won't come back to be recognised as a duplicate.
    Kept no matter what: anything you decided on yourself, anything still
    online (needed to recognise it next cycle, and for a rescore), and
    anything with a letter, CV or interview prep attached."""
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat()
    deleted = conn.execute(
        """
        DELETE FROM jobs
        WHERE status = 'rejected' AND (rejected_stage = 'scoring' OR rejected_stage IS NULL)
          AND closed_at IS NOT NULL AND closed_at < ?
          AND id NOT IN (SELECT job_id FROM letters WHERE job_id IS NOT NULL)
          AND id NOT IN (SELECT job_id FROM cv_variants WHERE job_id IS NOT NULL)
          AND id NOT IN (SELECT job_id FROM interview_preps WHERE job_id IS NOT NULL)
        """,
        (cutoff,),
    ).rowcount
    conn.commit()
    return deleted


def close_missing(conn: sqlite3.Connection, cycle_start: str) -> int:
    # Only for companies we fully heard back from this cycle (see
    # _fully_scraped) -- closing based on a company whose scrape failed or
    # was skipped would close everything it has, which is exactly the
    # opposite of what a failed scrape should cause. last_seen_at IS NULL
    # covers rows written before this column existed, or by the DRY_RUN
    # sample-fixture path (which doesn't go through _safe_fetch, so never
    # appears in SCRAPE_SUCCESSES either) -- treated the same as "stale":
    # no confirmation this is still live.
    closed = 0
    for company, cutoff in _fully_scraped(cycle_start).items():
        cur = conn.execute(
            "UPDATE jobs SET closed_at = ? WHERE company = ? AND closed_at IS NULL "
            "AND (last_seen_at IS NULL OR last_seen_at < ?)",
            (cycle_start, company, cutoff),
        )
        closed += cur.rowcount
    conn.commit()
    return closed


HUB_LISTING_FIELDS = [
    "source", "external_id", "title", "company", "location", "url", "description", "scraped_at", "last_seen_at",
]


def push_to_hub(conn: sqlite3.Connection, config: dict) -> str | None:
    """Returns how the push went, for the Health page (None: no hub set up)."""
    # Entirely opt-in -- HUB_URL unset means this feature doesn't exist, so a
    # fresh self-hosted instance never pushes anywhere unless you deliberately
    # configure it (see README.md's hub-integration section). Only the
    # generic listing fields go out -- never relevance_score, status, or
    # anything from letters/interview_preps/cv_variants, all of which stay
    # entirely private on this machine. Best-effort, same spirit as
    # _safe_fetch: an unreachable hub must never break the scrape cycle.
    hub_url = os.environ.get("HUB_URL")
    if not hub_url:
        return None
    if not _fully_scraped():
        # Nothing confirmed reachable this cycle (e.g. total network outage)
        # -- an empty scraped_ok would be rejected by the Hub anyway (it
        # refuses to change liveness for coverage it wasn't given), so skip
        # the call rather than send a payload that can't do anything.
        print("[hub_push] skipped -- nothing was successfully scraped this cycle")
        return "skipped: nothing was scraped successfully this cycle"

    # Only currently-open listings, not the entire table ever scraped -- was
    # previously unbounded and grew forever. scraped_ok tells the Hub which
    # companies this snapshot is authoritative for, so it only deactivates
    # within what we actually just confirmed, never a company we didn't
    # touch this cycle.
    rows = conn.execute(
        f"SELECT {', '.join(HUB_LISTING_FIELDS)} FROM jobs WHERE closed_at IS NULL"
    ).fetchall()

    # category/segment live only in companies.yaml (not the jobs table --
    # no need to duplicate them there), so look them up by company name at
    # push time. The Hub stores these alongside each listing so its own
    # email-alerts feature can filter on them the same way companies.html
    # does; absent for a company with no segment (the "established" default).
    category_by_company = {c["name"]: (c.get("category"), c.get("segment")) for c in config.get("companies", [])}

    listings = []
    for row in rows:
        listing = dict(row)
        category, segment = category_by_company.get(listing["company"], (None, None))
        listing["category"] = category
        listing["segment"] = segment
        listings.append(listing)

    payload = {
        "scraped_ok": [{"source": company, "company": company} for company in sorted(_fully_scraped())],
        "listings": listings,
    }
    try:
        resp = requests.post(
            f"{hub_url.rstrip('/')}/ingest",
            json=payload,
            headers={"Authorization": f"Bearer {os.environ.get('HUB_PUSH_TOKEN')}"},
            timeout=120,
        )
    except requests.exceptions.RequestException as exc:
        print(f"[hub_push] skipped, hub unreachable: {exc}")
        return f"failed: hub unreachable ({type(exc).__name__})"

    # A non-2xx response (e.g. nginx's own 413 when a payload outgrew its
    # client_max_body_size -- exactly what silently happened here for
    # months, since nothing checked this before) must not disappear the
    # way it did previously: no exception is raised for an HTTP error
    # status, only for network-level failures like the except above, so
    # this needs its own explicit check. Reuses the existing scrape-
    # failure Telegram digest (_report_scrape_failures) rather than a
    # separate alerting path -- a failed push is exactly the kind of
    # thing that digest exists to surface.
    if not resp.ok:
        message = f"hub_push: HTTP {resp.status_code}: {resp.text[:200]}"
        SCRAPE_FAILURES.append(message)
        print(f"[hub_push] {message}")
        return f"failed: HTTP {resp.status_code}"
    return f"ok: {len(listings)} open listings, {len(payload['scraped_ok'])} companies covered"


def _short_error(detail: str) -> str:
    # "network error: 429 Client Error: Too Many Requests for url: ..." ->
    # "429 Too Many Requests"; a traceback -> its last line.
    match = re.search(r"(\d{3}) (?:Client|Server) Error: (.+?) for url", detail)
    if match:
        return f"{match.group(1)} {match.group(2)}"
    lines = [line.strip() for line in detail.strip().splitlines() if line.strip()]
    return (lines[-1] if lines else detail)[:100]


def _failure_records(failures: list[str]) -> list[dict]:
    # The same "platform:company" source and short error the Telegram digest
    # groups by, one record per failed call, for the Health page.
    records = []
    for failure in failures:
        label, _, detail = failure.partition(": ")
        records.append({"source": ":".join(label.split(":")[:2]), "error": _short_error(detail)})
    return records


def _summarize_failures(failures: list[str], max_lines: int = 15, max_companies: int = 6) -> str:
    # One line per kind of error, listing the companies it hit, instead of
    # one line per company x keyword: a single Workday rate limit used to
    # fill the whole message with 15 Nike keywords. Also keeps the message
    # well under Telegram's 4096-character limit (a longer one is rejected
    # with a 400, which took down the whole cycle at the end of October).
    groups: dict[str, dict[str, int]] = {}
    for failure in failures:
        label, _, detail = failure.partition(": ")
        parts = label.split(":")
        source = ":".join(parts[:2])
        error = _short_error(detail)
        groups.setdefault(error, {})
        groups[error][source] = groups[error].get(source, 0) + 1

    ordered = sorted(groups.items(), key=lambda item: -sum(item[1].values()))
    lines = []
    for error, sources in ordered[:max_lines]:
        names = sorted(sources, key=lambda name: -sources[name])
        shown = ", ".join(names[:max_companies])
        if len(names) > max_companies:
            shown += f" +{len(names) - max_companies} more"
        lines.append(f"- {error} ({sum(sources.values())}x): {shown}")
    if len(ordered) > max_lines:
        lines.append(f"...and {len(ordered) - max_lines} more kinds of error")

    companies = {":".join(f.partition(": ")[0].split(":")[:2]) for f in failures}
    summary = (
        f"{len(failures)} scraper call(s) failed this cycle, at {len(companies)} source(s):\n"
        + "\n".join(lines)
        + "\n(details: journalctl -u job-radar.service)"
    )
    return summary[:4000]


def _report_scrape_failures(conn: sqlite3.Connection, dry_run: bool) -> None:
    # A site that stays broken would otherwise page you every 3 hours,
    # forever -- once per calendar day (UTC) is enough to know about it
    # without it becoming noise you learn to ignore.
    if not SCRAPE_FAILURES:
        return
    today = datetime.now(timezone.utc).date().isoformat()
    row = conn.execute("SELECT value FROM app_state WHERE key = 'scrape_failure_report_date'").fetchone()
    if row and row["value"] == today:
        return

    summary = _summarize_failures(SCRAPE_FAILURES)

    if dry_run:
        print(f"[DRY_RUN] would send a scrape-failure summary over Telegram:\n{summary}")
    else:
        send_message(summary)

    conn.execute(
        "INSERT INTO app_state (key, value) VALUES ('scrape_failure_report_date', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (today,),
    )
    conn.commit()


def run(scrape_live: bool, dry_run: bool) -> dict:
    """
    Slow cycle (runs on the 3-hour systemd timer): scrape, score, and send a
    Telegram approval request for every newly-scored job. Doesn't process
    Telegram replies itself and doesn't generate letters -- that happens in
    approval_worker.py, as a separate fast cycle (~90s), so an approval/
    rejection doesn't have to wait for the next scrape run. Also: both cycles
    would otherwise race on the same Telegram offset (app_state).
    """
    conn = get_db()
    config = load_config()
    run_id = start_run(conn, "scrape")

    SCRAPE_FAILURES.clear()
    SCRAPE_SUCCESSES.clear()
    SCRAPE_FAILED_COMPANIES.clear()
    WORKDAY_COMPANIES.clear()
    WORKDAY_SWEEP_DONE.clear()
    PARKED_COMPANIES.clear()
    cycle_start = datetime.now(timezone.utc).isoformat()

    scraped = scrape(scrape_live, config, conn, cycle_start)
    store_jobs(conn, scraped, cycle_start)
    closed_count = close_missing(conn, cycle_start)
    pruned_count = prune_filtered(conn)

    scored_count = score_jobs(conn, config)

    # Ask for approval (Telegram or dashboard) on every newly-scored job before
    # the expensive steps run -- fetching the job description, the relevance
    # check, and letter generation all cost Claude API calls. In DRY_RUN there's
    # no real cost anyway, so auto-approve right away to keep the whole flow
    # testable end to end.
    requested_ids = []
    for row in conn.execute("SELECT * FROM jobs WHERE status = 'scored'").fetchall():
        job = dict(row)
        if dry_run:
            print("[DRY_RUN] would send an approval request (auto-approved):\n" + build_approval_request_text(job))
            conn.execute("UPDATE jobs SET status = 'approved' WHERE id = ?", (job["id"],))
        else:
            result = send_approval_request(job)
            message_id = result.get("result", {}).get("message_id")
            conn.execute(
                "UPDATE jobs SET status = 'pending_approval', telegram_message_id = ? WHERE id = ?",
                (message_id, job["id"]),
            )
        conn.commit()
        requested_ids.append(job["id"])

    hub_status = push_to_hub(conn, config)
    _report_scrape_failures(conn, dry_run)

    summary = {
        "scraped": len(scraped),
        "scored": scored_count,
        "scrape_failures": len(SCRAPE_FAILURES),
        "closed": closed_count,
        "pruned": pruned_count,
        "approval_requested": len(requested_ids),
    }
    finish_run(conn, run_id, {**summary, "live": scrape_live, "dry_run": dry_run},
               failures=_failure_records(SCRAPE_FAILURES), hub=hub_status)
    conn.close()
    return summary


if __name__ == "__main__":
    load_dotenv(ROOT / ".env")  # does nothing if .env doesn't exist yet

    # Decoupled on purpose: SCRAPE_LIVE only controls fetching jobs (Workday
    # etc., public, no credentials needed). DRY_RUN controls the costly/
    # external steps (Claude API for the letter generator, Telegram sends) and
    # requires real credentials in .env once you set it to false.
    scrape_live = os.environ.get("SCRAPE_LIVE", "false").lower() == "true"
    dry_run = os.environ.get("DRY_RUN", "true").lower() == "true"

    result = run(scrape_live=scrape_live, dry_run=dry_run)
    print(result)
