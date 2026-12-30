"""
The Settings page's project cards: they round-trip letters/projects.json
unchanged, edit/add/remove projects, keep ids (the regenerate picker uses
them) and fields the form doesn't know about. Works on a temp copy.
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp())
os.environ["JOB_RADAR_DB_PATH"] = str(TMP / "test.db")

from dashboard import settings as settings_store
from dashboard.app import app

ORIGIN = {"Origin": "http://localhost"}


def as_form(cards: list[dict]) -> dict:
    form = {}
    for n, card in enumerate(cards):
        for field, value in card.items():
            form[f"p-{n}-{field}"] = value
    return form


def test_cards():
    path = TMP / "projects.json"
    projects = json.loads((ROOT / "letters" / "projects.example.json").read_text())
    projects[0]["extra_field"] = "kept"  # not on the form
    projects[0]["tech_stack"] = ["Supabase (DB, auth, storage)", "Python"]  # a comma inside brackets is one item
    path.write_text(json.dumps(projects, indent=2, ensure_ascii=False) + "\n")
    settings_store.PROJECTS_PATH = path

    cards = settings_store.project_form_values()
    assert len(cards) == len(projects)

    # Saving the cards as shown changes nothing.
    saved, _ = settings_store.parse_projects_form(as_form(cards))
    assert saved == projects, "a no-op save changed the projects"

    # Edit one, remove one, add one.
    cards[0]["outcome"] = "Saved 10 hours a week"
    cards[0]["tags"] = "ecommerce,  ai ,scraping"
    cards[1]["remove"] = "1"
    cards.append({"id": "", "name": "Side Project!", "one_liner": "A thing", "role": "Solo", "outcome": "",
                  "highlights": "- First\n\n• Second\n", "tech_stack": "Python", "tags": ""})
    cards.append({"id": "", "name": "", "one_liner": "", "role": "", "outcome": "",
                  "highlights": "", "tech_stack": "", "tags": ""})  # a blank card is ignored
    saved, _ = settings_store.parse_projects_form(as_form(cards))
    assert len(saved) == len(projects)  # -1 removed, +1 added
    assert saved[0]["outcome"] == "Saved 10 hours a week" and saved[0]["tags"] == ["ecommerce", "ai", "scraping"]
    assert saved[0]["id"] == projects[0]["id"] and saved[0]["extra_field"] == "kept"
    assert projects[1]["id"] not in [p["id"] for p in saved]
    new = saved[-1]
    assert new["id"] == "side-project" and new["highlights"] == ["First", "Second"], new

    # A card with content but no name: refused, and what was entered comes back.
    cards[-1]["one_liner"] = "No name yet"
    try:
        settings_store.parse_projects_form(as_form(cards))
    except settings_store.SettingsError as exc:
        assert list(exc.errors) == [f"p-{len(cards) - 1}-name"] and exc.entered[-1]["one_liner"] == "No name yet"
    else:
        raise AssertionError("a project without a name was accepted")


def test_page_and_save():
    client = app.test_client()
    page = client.get("/settings").get_data(as_text=True)
    assert 'id="projects"' in page and "data-project-template" in page and 'name="p-0-name"' in page

    cards = settings_store.project_form_values()
    cards[0]["name"] = "Renamed project"
    response = client.post("/settings/projects", data=as_form(cards), headers=ORIGIN)
    assert response.status_code == 302 and "saved=projects" in response.headers["Location"]
    assert json.loads(settings_store.PROJECTS_PATH.read_text())[0]["name"] == "Renamed project"
    assert settings_store.PROJECTS_PATH.with_name("projects.json.bak").exists()

    cards[0]["name"] = ""
    response = client.post("/settings/projects", data=as_form(cards), headers=ORIGIN)
    assert response.status_code == 400 and "Give the project a name" in response.get_data(as_text=True)


if __name__ == "__main__":
    test_cards()
    test_page_and_save()
    shutil.rmtree(TMP)
    print("Test passed")
