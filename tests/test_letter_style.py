"""
Letter style settings: parsed and saved into profile.yaml's `letter:`
section without disturbing the rest of the file, turned into the letter
prompt, and used to pick the letter's language.
"""
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Throwaway database, set before anything reads the path.
TMP = Path(tempfile.mkdtemp())
os.environ["JOB_RADAR_DB_PATH"] = str(TMP / "test.db")
os.environ["DRY_RUN"] = "true"

import dashboard.app as dashboard_app
from dashboard import settings as settings_store
from dashboard.app import app, get_db
from letters import letter_style

for key in ("HUB_URL", "HUB_PUSH_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
    os.environ.pop(key, None)

ORIGIN = {"Origin": "http://localhost"}
FORM = {
    "language": "posting", "tone": "formal", "length_words": "300", "layout": "story", "cv_format": "ats",
    "always_include": "Available from 1 March\n", "never_include": "My current employer by name",
    "extra_instructions": "End with a line about a call.\nKeep it modest.",
    "closing_note": "Written with the help of my own tool. Who I really am: www.example.com",
}
DUTCH_POSTING = ("Wij zoeken een programmamanager met ervaring in data en AI. Je werkt met collega's in de hele "
                 "organisatie aan het programma. Wat vragen wij van jou: kennis van data, een opleiding op "
                 "academisch niveau en ervaring met verandering. Wij bieden een goed salaris en een fijne werkgever. " * 2)


def test_parse_and_save():
    values = settings_store.parse_style_form(FORM)
    assert values["length_words"] == 300 and values["always_include"] == ["Available from 1 March"]
    try:
        settings_store.parse_style_form({**FORM, "tone": "shouty", "length_words": "5000"})
    except settings_store.SettingsError as exc:
        assert set(exc.errors) == {"tone", "length_words"}, exc.errors
    else:
        raise AssertionError("invalid style accepted")

    # A profile from before the `letter:` section existed: it's added, the rest stays as it was.
    original = (ROOT / "profile.example.yaml").read_text().split("\n# How cover letters are written")[0] + "\n"
    path = TMP / "profile.yaml"
    path.write_text(original)
    assert letter_style.load_style(yaml.safe_load(original)) == letter_style.DEFAULTS
    settings_store.save_style(values, path)
    written = path.read_text()
    assert written.startswith(original.rstrip("\n")), "the existing part of the profile changed"
    saved = yaml.safe_load(written)["letter"]
    assert saved["tone"] == "formal" and saved["extra_instructions"].strip() == FORM["extra_instructions"]
    assert "extra_instructions: |" in written  # several lines stay readable
    assert saved["closing_note"] == FORM["closing_note"]
    # Saving the same again changes nothing.
    settings_store.save_style(values, path)
    assert path.read_text() == written


def test_prompt_and_language():
    style = {**letter_style.DEFAULTS, **settings_store.parse_style_form(FORM)}
    guide = letter_style.style_guide("nl", "Sam Example", style)
    for expected in ('"u"', "one concrete moment from a project", "about 300 words", "Available from 1 March",
                     "My current employer by name", "End with a line about a call.", "Never comment on the job posting",
                     "after the sign-off", "Who I really am: www.example.com"):
        assert expected in guide, expected
    assert "Write the whole letter in Dutch" in guide
    assert "closing note" not in letter_style.style_guide("nl", "Sam Example", letter_style.DEFAULTS)

    assert letter_style.letter_language(DUTCH_POSTING, style) == "nl"
    assert letter_style.letter_language(DUTCH_POSTING, {**style, "language": "en"}) == "en"
    assert letter_style.letter_language("We are looking for a product manager to join our team.", {**style, "language": "nl"}) == "nl"


def test_settings_page_and_regenerate_language():
    client = app.test_client()
    page = client.get("/settings").get_data(as_text=True)
    assert 'id="style"' in page and 'name="extra_instructions"' in page and 'name="closing_note"' in page

    # Regenerate with only a language switch: a new letter in the other language.
    conn = get_db()
    job_id = conn.execute(
        "INSERT INTO jobs (source, external_id, title, company, url, description, status) "
        "VALUES ('Acme', '1', 'Programmamanager AI', 'Acme', 'https://example.com', ?, 'letter_drafted')",
        (DUTCH_POSTING,),
    ).lastrowid
    conn.execute("INSERT INTO letters (job_id, draft, generated_at, language) VALUES (?, 'Dear Acme,', CURRENT_TIMESTAMP, 'en')", (job_id,))
    conn.commit()
    conn.close()
    page = client.get(f"/job/{job_id}").get_data(as_text=True)
    assert "Write it in Dutch" in page
    client.post(f"/job/{job_id}/regenerate", data={"language": "nl"}, headers=ORIGIN)
    conn = sqlite3.connect(os.environ["JOB_RADAR_DB_PATH"])
    assert conn.execute("SELECT language FROM letters WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()[0] == "nl"
    conn.close()


def test_layouts():
    for key in letter_style.LAYOUT_CHOICES:
        assert letter_style.LAYOUT_RULES[key] and letter_style.LAYOUT_SKELETONS[key], key
    base = letter_style.DEFAULTS
    assert "bulleted list" in letter_style.style_guide("en", "Sam Example", base)
    short = letter_style.style_guide("en", "Sam Example", base, layout="short")
    assert "120-150 words in total" in short and "about 350 words" not in short
    requirements = letter_style.style_guide("en", "Sam Example", {**base, "layout": "requirements"})
    assert "most important requirements" in requirements
    # Settings saved before layouts existed.
    assert letter_style.load_style({"letter": {"structure": "prose"}})["layout"] == "claim_evidence"
    assert letter_style.load_style({"letter": {"layout": "nonsense", "cv_format": "x"}})["cv_format"] == "classic"


def test_regenerate_with_another_layout():
    client = app.test_client()
    conn = get_db()
    job_id = conn.execute(
        "INSERT INTO jobs (source, external_id, title, company, url, description, status) "
        "VALUES ('Acme', '2', 'Data lead', 'Acme', 'https://example.com', 'x', 'letter_drafted')"
    ).lastrowid
    conn.execute("INSERT INTO letters (job_id, draft, generated_at, language) VALUES (?, 'Dear Acme,', CURRENT_TIMESTAMP, 'en')", (job_id,))
    conn.commit()
    conn.close()
    assert "Rebuild as: Story" in client.get(f"/job/{job_id}").get_data(as_text=True)
    client.post(f"/job/{job_id}/regenerate", data={"layout": "story"}, headers=ORIGIN)
    conn = sqlite3.connect(os.environ["JOB_RADAR_DB_PATH"])
    draft = conn.execute("SELECT draft FROM letters WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()[0]
    conn.close()
    assert 'Rebuild it with the "Story" layout' in draft  # the DRY_RUN draft echoes the feedback


if __name__ == "__main__":
    test_parse_and_save()
    test_prompt_and_language()
    test_settings_page_and_regenerate_language()
    test_layouts()
    test_regenerate_with_another_layout()
    shutil.rmtree(TMP)
    print("Test passed")
