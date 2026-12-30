"""
The job page's Apply steps: documents, copy, the employer's page or a mail
draft to an address the posting gives, then marking it sent yourself.
Nothing in them sends anything -- this checks that it's all links and that
the only state change is the explicit "I've sent it".
"""
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Throwaway database, set before the dashboard reads its path at import.
TMP = Path(tempfile.mkdtemp())
os.environ["JOB_RADAR_DB_PATH"] = str(TMP / "test.db")

from dashboard.app import _application_emails, app, get_db

ORIGIN = {"Origin": "http://localhost"}
DESCRIPTION = (
    "Wij zoeken een productmanager. Stuur je cv naar werken@acme.nl. "
    "Vragen over je gegevens: privacy@acme.nl. Reageren op no-reply@acme.nl werkt niet."
)


def make_jobs() -> tuple[int, int]:
    conn = get_db()  # the dashboard creates the schema itself
    with_letter = conn.execute(
        "INSERT INTO jobs (source, external_id, title, company, location, url, description, status) "
        "VALUES ('Acme', '1', 'Productmanager', 'Acme', 'Amsterdam', 'https://example.com/apply', ?, 'letter_drafted')",
        (DESCRIPTION,),
    ).lastrowid
    conn.execute(
        "INSERT INTO letters (job_id, draft, generated_at, language) VALUES (?, ?, CURRENT_TIMESTAMP, 'nl')",
        (with_letter, "Beste Acme,\n\nGraag solliciteer ik.\n\nMet vriendelijke groet"),
    )
    without_letter = conn.execute(
        "INSERT INTO jobs (source, external_id, title, company, location, url, status) "
        "VALUES ('Acme', '2', 'Designer', 'Acme', 'Amsterdam', 'https://example.com/2', 'approved')"
    ).lastrowid
    conn.commit()
    conn.close()
    return with_letter, without_letter


def test_emails():
    assert _application_emails(DESCRIPTION) == ["werken@acme.nl"]
    assert _application_emails("jobs@a.com, Jobs@A.com, b@c.co.uk, d@e.io, f@g.org.") == ["jobs@a.com", "b@c.co.uk", "d@e.io"]
    assert _application_emails(None) == []


def test_apply_card():
    with_letter, without_letter = make_jobs()
    client = app.test_client()

    page = client.get(f"/job/{with_letter}").get_data(as_text=True)
    assert 'id="apply"' in page
    assert 'href="mailto:werken@acme.nl"' in page and "privacy@acme.nl" not in page.split('id="apply"')[1].split("</ol>")[0]
    assert 'data-subject="Sollicitatie: Productmanager"' in page  # Dutch letter, Dutch subject
    assert 'href="https://example.com/apply"' in page
    assert page.count('value="sent"') == 1  # the Apply card replaces the old "Mark as sent"

    # Every document link in it works.
    for path in (f"/job/{with_letter}/download.pdf", "/cv/download.pdf?lang=nl"):
        response = client.get(path)
        assert response.status_code == 200 and response.data[:4] == b"%PDF", path

    # No letter yet: no Apply card.
    assert 'id="apply"' not in client.get(f"/job/{without_letter}").get_data(as_text=True)

    # Viewing the page changed nothing; only "I've sent it" does.
    conn = sqlite3.connect(os.environ["JOB_RADAR_DB_PATH"])
    assert conn.execute("SELECT status FROM jobs WHERE id = ?", (with_letter,)).fetchone()[0] == "letter_drafted"
    response = client.post(f"/job/{with_letter}/status", data={"status": "sent", "return_to": "job"}, headers=ORIGIN)
    assert response.status_code == 302 and response.headers["Location"].endswith(f"/job/{with_letter}")
    status, sent_at = conn.execute("SELECT status, sent_at FROM jobs WHERE id = ?", (with_letter,)).fetchone()
    assert status == "sent" and sent_at
    conn.close()
    assert 'id="apply"' not in client.get(f"/job/{with_letter}").get_data(as_text=True)


if __name__ == "__main__":
    test_emails()
    test_apply_card()
    shutil.rmtree(TMP)
    print("Test passed")
