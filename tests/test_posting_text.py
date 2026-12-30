"""
No letter without the job text: Approve fetches it right away, and when
that fails the job waits as 'needs_text' for you to paste it -- in the
dashboard and in the approval worker (Telegram approvals). The fetch is
faked here; nothing contacts a real site.
"""
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Throwaway database, set before anything reads the path.
TMP = Path(tempfile.mkdtemp())
os.environ["JOB_RADAR_DB_PATH"] = str(TMP / "test.db")
os.environ["DRY_RUN"] = "true"

import approval_worker
import dashboard.app as dashboard_app
from dashboard.app import app, get_db
from letters import description_fetcher
from letters.generator import detect_language

# dashboard.app loads the real .env (without overriding the above): keep
# this test away from real Telegram/hub credentials.
for key in ("HUB_URL", "HUB_PUSH_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
    os.environ.pop(key, None)

ORIGIN = {"Origin": "http://localhost"}
DUTCH_POSTING = (
    "Als programmamanager AI ben je verantwoordelijk voor het programma waarmee wij kunstmatige intelligentie "
    "verantwoord inzetten in de hele organisatie. Je werkt met collega's van IT, data en de business aan een "
    "portfolio van toepassingen. Wat vragen wij van jou: ervaring met het leiden van programma's, kennis van "
    "data en AI, en een opleiding op academisch niveau. Wij bieden een salaris tot 7000 euro en een fijne werkgever."
)


def add_job(conn, ext_id, status, description=None):
    return conn.execute(
        "INSERT INTO jobs (source, external_id, title, company, location, url, description, status, relevance_score) "
        "VALUES ('Acme', ?, 'Programmamanager AI', 'Acme', 'Utrecht', 'https://example.com/' || ?, ?, ?, 0.9)",
        (ext_id, ext_id, description, status),
    ).lastrowid


def status_of(job_id):
    conn = sqlite3.connect(os.environ["JOB_RADAR_DB_PATH"])
    row = conn.execute("SELECT status, description FROM jobs WHERE id = ?", (job_id,)).fetchone()
    conn.close()
    return row


def test_fetch_posting_reasons():
    def gone(job, company):
        response = requests.Response()
        response.status_code = 404
        raise requests.exceptions.HTTPError(response=response)

    config = {"companies": [{"name": "Acme", "ats": "fake"}]}
    job = {"title": "x", "company": "Acme", "url": "https://example.com/x"}
    original = dict(description_fetcher.FETCHERS_BY_ATS)
    try:
        description_fetcher.FETCHERS_BY_ATS["fake"] = gone
        text, problem = description_fetcher.fetch_posting(job, config)
        assert text is None and "404" in problem
        description_fetcher.FETCHERS_BY_ATS["fake"] = lambda job, company: "Enable JavaScript to view this page."
        text, problem = description_fetcher.fetch_posting(job, config)
        assert text is None and "almost no text" in problem
        description_fetcher.FETCHERS_BY_ATS["fake"] = lambda job, company: DUTCH_POSTING
        assert description_fetcher.fetch_posting(job, config) == (DUTCH_POSTING, None)
        # Text stored at scrape time is used as is, without a request.
        assert description_fetcher.fetch_posting({**job, "description": DUTCH_POSTING}, {"companies": []})[0] == DUTCH_POSTING
    finally:
        description_fetcher.FETCHERS_BY_ATS.clear()
        description_fetcher.FETCHERS_BY_ATS.update(original)


def test_language_comes_from_the_text():
    assert detect_language(DUTCH_POSTING) == "nl"
    assert detect_language("Programmamanager Artificial Intelligence (AI)") == "en"  # why the title alone isn't enough
    assert detect_language("Unser Ziel ist eine Solaranlage auf jedem Dach und wir suchen dich für unser Team.") == "en"


def test_dashboard_approve():
    conn = get_db()
    fetchable = add_job(conn, "1", "pending_approval")
    unfetchable = add_job(conn, "2", "pending_approval")
    conn.commit()
    conn.close()
    client = app.test_client()
    real = dashboard_app.fetch_posting
    dashboard_app.fetch_posting = lambda job, config: (
        (DUTCH_POSTING, None) if job["id"] == fetchable else (None, "the employer's site couldn't be reached"))
    try:
        response = client.post(f"/job/{fetchable}/status", data={"status": "approved"}, headers=ORIGIN)
        assert "approved=1" in response.headers["Location"]
        assert status_of(fetchable) == ("approved", DUTCH_POSTING)

        response = client.post(f"/job/{unfetchable}/status", data={"status": "approved"}, headers=ORIGIN)
        assert "text_problem=" in response.headers["Location"]
        assert status_of(unfetchable)[0] == "needs_text"
    finally:
        dashboard_app.fetch_posting = real

    page = client.get(f"/job/{unfetchable}").get_data(as_text=True)
    assert "Job posting text needed" in page and 'name="posting_text"' in page
    assert "Try fetching the job text again" in page
    # It's listed (and counted) under Needs review.
    assert f"REF-{unfetchable}" in client.get("/?status=pending_approval").get_data(as_text=True)

    # Too short to be a posting: refused. The whole text: saved and approved.
    response = client.post(f"/job/{unfetchable}/posting_text", data={"posting_text": "Programmamanager AI"}, headers=ORIGIN)
    assert "text_problem=" in response.headers["Location"] and status_of(unfetchable)[0] == "needs_text"
    client.post(f"/job/{unfetchable}/posting_text", data={"posting_text": DUTCH_POSTING}, headers=ORIGIN)
    assert status_of(unfetchable) == ("approved", DUTCH_POSTING)

    # The fetched text shows on the page.
    assert "Job posting" in client.get(f"/job/{fetchable}").get_data(as_text=True)


def test_worker_needs_text():
    conn = get_db()
    conn.execute("UPDATE jobs SET status = 'rejected' WHERE status = 'approved'")  # from the test above
    no_text = add_job(conn, "3", "approved")
    conn.commit()
    conn.close()

    sent = []
    real_fetch, real_send = approval_worker.fetch_posting, approval_worker.send_message
    approval_worker.fetch_posting = lambda job, config: (None, "the employer's site couldn't be reached")
    approval_worker.send_message = sent.append
    real_process = approval_worker.process_telegram_approvals
    approval_worker.process_telegram_approvals = lambda conn: 0
    try:
        # A real (not dry) run: no letter and no AI call, a message instead.
        result = approval_worker.run_approvals(dry_run=False)
        assert result["needs_text"] == 1 and result["drafted"] == 0, result
        assert status_of(no_text)[0] == "needs_text"
        assert len(sent) == 1 and "couldn't get the job text" in sent[0]

        # Pasted in: the next run writes it, in the posting's language.
        approval_worker.fetch_posting = description_fetcher.fetch_posting
        conn = sqlite3.connect(os.environ["JOB_RADAR_DB_PATH"])
        conn.execute("UPDATE jobs SET status = 'approved', description = ? WHERE id = ?", (DUTCH_POSTING, no_text))
        conn.commit()
        result = approval_worker.run_approvals(dry_run=True)
        assert result["drafted"] == 1, result
        language = conn.execute("SELECT language FROM letters WHERE job_id = ?", (no_text,)).fetchone()[0]
        assert language == "nl", language
        conn.close()
    finally:
        approval_worker.fetch_posting, approval_worker.send_message = real_fetch, real_send
        approval_worker.process_telegram_approvals = real_process


if __name__ == "__main__":
    test_fetch_posting_reasons()
    test_language_comes_from_the_text()
    test_dashboard_approve()
    test_worker_needs_text()
    shutil.rmtree(TMP)
    print("Test passed")
