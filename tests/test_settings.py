import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# The dashboard reads its database path at import -- point it at a throwaway
# one before importing it, so this test never touches db/job_radar.db.
TMP = Path(tempfile.mkdtemp())
os.environ["JOB_RADAR_DB_PATH"] = str(TMP / "test.db")

import yaml

from db.migrations import ensure_columns
from matching.scorer import rescore_open_jobs

from dashboard import settings as settings_store
from dashboard.app import app

SCHEMA_PATH = ROOT / "db" / "schema.sql"

BASE_CONFIG = {
    "companies": [],
    "keywords": ["director", "manager"],
    "keyword_weights": {"manager": 0.5},
    "location": {
        "center": "Amsterdam", "bonus_cities": ["Amsterdam"],
        "netherlands_markers": ["netherlands", "amsterdam"], "foreign_markers": ["germany"],
        "outside_netherlands_penalty": -2,
    },
    "scoring": {"threshold": 0.6, "exclude_title_keywords": ["intern"]},
}

# (title, location, status, rejected_stage)
JOBS = [
    ("Marketing Director", "Amsterdam", "pending_approval", None),       # you haven't decided yet: untouched
    ("Product Manager", "Amsterdam", "rejected", "scoring"),             # 0.475 -- a score rejected it
    ("Product Manager", "Utrecht", "rejected", "review"),                # you rejected it: untouched
    ("Sales Director", "Berlin, Germany", "rejected", "scoring"),        # abroad, stays out
    ("Head of Data", "Amsterdam", "scored", None),                       # 0.3 -- drops out when re-scored
]


def make_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_PATH.read_text())
    ensure_columns(conn)
    for i, (title, location, status, stage) in enumerate(JOBS):
        conn.execute(
            "INSERT INTO jobs (source, external_id, title, company, location, url, status, rejected_stage) "
            "VALUES ('Acme', ?, ?, 'Acme', ?, 'https://example.com', ?, ?)",
            (str(i), title, location, status, stage),
        )
    conn.commit()
    return conn


def test_form_round_trip():
    form = settings_store.search_form_values({**BASE_CONFIG})
    assert form["keywords"] == "director\nmanager: 0.5", form["keywords"]
    values = settings_store.parse_search_form({**form, "keywords": "Director\nmanager: 0,25\n\n"})
    assert values["keywords"] == ["Director", "manager"]
    assert values["keyword_weights"] == {"manager": 0.25}
    assert values["threshold"] == 0.6 and values["outside_netherlands_penalty"] == -2

    try:
        settings_store.parse_search_form({**form, "keywords": "", "threshold": "2", "center": ""})
    except settings_store.SettingsError as exc:
        assert set(exc.errors) == {"keywords", "threshold", "center"}, exc.errors
    else:
        raise AssertionError("invalid form was accepted")


def test_save_keeps_comments():
    profile = TMP / "profile.yaml"
    shutil.copy(ROOT / "profile.example.yaml", profile)
    original = profile.read_text()
    values = settings_store.parse_search_form({
        **settings_store.search_form_values(yaml.safe_load(original)),
        "keywords": "head of\ndirector: 0.8", "threshold": "0.7",
    })
    settings_store.save_search_values(values, profile)
    settings_store.save_sender({"name": "Sam Example", "address": "", "email": "sam@example.com", "url": "example.com"}, profile)
    saved = profile.read_text()

    original_comments = [line.strip() for line in original.splitlines() if line.strip().startswith("#")]
    saved_comments = [line.strip() for line in saved.splitlines() if line.strip().startswith("#")]
    assert saved_comments == original_comments, "a comment in profile.yaml was lost or moved"

    data = yaml.safe_load(saved)
    assert data["keywords"] == ["head of", "director"]
    assert data["keyword_weights"] == {"director": 0.8}
    assert data["scoring"]["threshold"] == 0.7
    assert data["sender"]["name"] == "Sam Example"
    assert (TMP / "profile.yaml.bak").exists()


def test_preview_and_rescore():
    conn = make_db(TMP / "rescore.db")
    lower = {**BASE_CONFIG, "scoring": {**BASE_CONFIG["scoring"], "threshold": 0.4}}
    result = settings_store.preview(conn, BASE_CONFIG, lower)
    assert (result["above_old"], result["above_new"], result["gained_count"]) == (1, 2, 1), result
    assert (result["to_review"], result["to_reject"]) == (1, 1), result

    moved = rescore_open_jobs(conn, lower)
    assert moved == {"moved_up": 1, "moved_down": 1}, moved
    status = {r["external_id"]: (r["status"], r["rejected_stage"]) for r in conn.execute("SELECT * FROM jobs")}
    assert status["0"] == ("pending_approval", None)
    assert status["1"] == ("scored", None)
    assert status["2"] == ("rejected", "review")
    assert status["3"] == ("rejected", "scoring")
    assert status["4"] == ("rejected", "scoring")

    # Needs review is re-scored too: a newly excluded title drops out, one
    # that stays in only gets its new score (no second approval request).
    conn.execute("INSERT INTO jobs (source, external_id, title, company, location, status, relevance_score) "
                 "VALUES ('Acme', '5', 'Marketing Director Intern', 'Acme', 'Amsterdam', 'pending_approval', 1.0)")
    conn.execute("UPDATE jobs SET relevance_score = 0.123 WHERE external_id = '0'")
    rescore_open_jobs(conn, lower)
    rows = {r["external_id"]: r for r in conn.execute("SELECT * FROM jobs")}
    assert (rows["5"]["status"], rows["5"]["rejected_stage"]) == ("rejected", "scoring")
    assert rows["0"]["status"] == "pending_approval" and rows["0"]["relevance_score"] == 0.65


def test_request_guards():
    make_db(TMP / "test.db").close()
    client = app.test_client()
    assert client.get("/settings").status_code == 200
    assert client.get("/settings", headers={"Host": "evil.example"}).status_code == 403, "DNS-rebinding host accepted"

    form = {**settings_store.search_form_values(BASE_CONFIG), "action": "preview"}
    assert client.post("/settings/search", data=form).status_code == 403, "POST without Origin accepted"
    assert client.post("/settings/search", data=form, headers={"Origin": "https://evil.example"}).status_code == 403
    ok = client.post("/settings/search", data=form, headers={"Origin": "http://localhost"})
    assert ok.status_code == 200 and b"With these settings" in ok.data
    bad = client.post("/settings/search", data={**form, "threshold": "x"}, headers={"Origin": "http://localhost"})
    assert bad.status_code == 400 and b"must be a number" in bad.data
    remote = client.post("/settings/search", data=form, headers={"Origin": "http://localhost"},
                         environ_base={"REMOTE_ADDR": "192.168.1.20"})
    assert remote.status_code == 403, "settings change from another machine accepted"


def test_ai_settings():
    env = TMP / ".env"
    env.write_text("# keep me\nDRY_RUN=true\nANTHROPIC_API_KEY=sk-ant-old-key-1234\n")
    form = {"provider": "anthropic", "anthropic_model": "other", "anthropic_model_other": "claude-opus-5-5",
            "openai_base_url": "https://api.openai.com/v1", "openai_model": "", "anthropic_api_key": "", "openai_api_key": ""}
    values = settings_store.parse_ai_form(form)
    assert values["ANTHROPIC_MODEL"] == "claude-opus-5-5"
    assert "ANTHROPIC_API_KEY" not in values, "an empty key field must keep the stored key"

    settings_store.save_env(values, env)
    text = env.read_text()
    assert text.startswith("# keep me\nDRY_RUN=true\nANTHROPIC_API_KEY=sk-ant-old-key-1234\n"), text
    assert "AI_PROVIDER=anthropic" in text and "ANTHROPIC_MODEL=claude-opus-5-5" in text
    assert oct(env.stat().st_mode & 0o777) == "0o600", "a file holding API keys must be private"

    settings_store.save_env({"ANTHROPIC_API_KEY": "sk-ant-new-key-5678"}, env)
    assert env.read_text().count("ANTHROPIC_API_KEY=") == 1 and "sk-ant-new-key-5678" in env.read_text()

    try:
        settings_store.parse_ai_form({**form, "provider": "openai_compatible", "openai_base_url": "localhost:11434"})
    except settings_store.SettingsError as exc:
        assert set(exc.errors) == {"openai_base_url", "openai_model"}, exc.errors
    else:
        raise AssertionError("invalid OpenAI-compatible settings were accepted")

    # The settings page must never send a stored key back to the browser.
    os.environ["ANTHROPIC_API_KEY"] = "sk-ant-secret-never-shown-9999"
    page = app.test_client().get("/settings").get_data(as_text=True)
    assert "sk-ant-secret-never-shown" not in page and "…9999" in page


def test_first_run(tmp: Path = TMP / "fresh"):
    from dashboard import first_run

    tmp.mkdir()
    (tmp / "profile.example.yaml").write_text("sender:\n  name: Your Name\n")
    (tmp / ".env.example").write_text("DRY_RUN=true\n")
    (tmp / "cv.example.txt").write_text("Example CV\n")
    paths = {"PROFILE_PATH": tmp / "profile.yaml", "PROFILE_TEMPLATE": tmp / "profile.example.yaml",
             "ENV_PATH": tmp / ".env", "ENV_TEMPLATE": tmp / ".env.example",
             "CV_PATH": tmp / "cv.txt", "CV_TEMPLATE": tmp / "cv.example.txt"}
    saved = {name: getattr(first_run, name) for name in paths}
    for name, path in paths.items():
        setattr(first_run, name, path)
    try:
        assert first_run.ensure_config_files() == ["profile.yaml", ".env"]
        assert (tmp / ".env").stat().st_mode & 0o777 == 0o600
        (tmp / ".env").write_text("DRY_RUN=false\n")
        assert first_run.ensure_config_files() == []  # never overwrites
        assert (tmp / ".env").read_text() == "DRY_RUN=false\n"

        assert first_run.needs_setup({"sender": {"name": "Your Name"}})
        assert first_run.needs_setup({"sender": {"name": "Sam"}})  # no CV yet
        (tmp / "cv.txt").write_text("Example CV\n")
        assert first_run.needs_setup({"sender": {"name": "Sam"}})  # still the example
        (tmp / "cv.txt").write_text("Sam, product lead\n")
        assert not first_run.needs_setup({"sender": {"name": "Sam"}})
    finally:
        for name, value in saved.items():
            setattr(first_run, name, value)


def test_setup_redirect():
    import dashboard.app as dashboard_app

    client = app.test_client()
    real = dashboard_app.needs_setup
    dashboard_app.needs_setup = lambda profile: True
    try:
        response = client.get("/")
        assert response.status_code == 302 and response.headers["Location"].endswith("/setup/details")
        for step in dashboard_app.SETUP_STEPS:
            page = client.get(f"/setup/{step}")
            assert page.status_code == 200, step
            assert 'class="sidebar"' not in page.get_data(as_text=True), step
        assert client.get("/static/does-not-exist.css").status_code == 404  # static isn't redirected
        # A step that's skipped saves nothing and moves on.
        response = client.post("/setup/ai", data={"action": "skip_step"}, headers={"Origin": "http://localhost"})
        assert response.headers["Location"].endswith("/setup/telegram")
        # "Look around first" sets a cookie that stops the redirect.
        client.get("/setup/skip")
        assert client.get("/").status_code == 200
    finally:
        dashboard_app.needs_setup = real
    assert app.test_client().get("/").status_code == 200  # configured: no redirect


def test_telegram_settings():
    os.environ["TELEGRAM_BOT_TOKEN"] = "123456:stored-token-never-shown-ABCD"
    values = settings_store.parse_telegram_form({"telegram_bot_token": "", "telegram_chat_id": "42"})
    assert values == {"TELEGRAM_CHAT_ID": "42"}, values  # empty token field keeps the stored one
    try:
        settings_store.parse_telegram_form({"telegram_bot_token": "not a token", "telegram_chat_id": "x"})
    except settings_store.SettingsError as exc:
        assert "telegram_bot_token" in exc.errors, exc.errors
    else:
        raise AssertionError("a malformed token was accepted")
    page = app.test_client().get("/settings").get_data(as_text=True)
    assert "stored-token-never-shown" not in page and "…ABCD" in page


if __name__ == "__main__":
    test_form_round_trip()
    test_save_keeps_comments()
    test_preview_and_rescore()
    test_request_guards()
    test_ai_settings()
    test_first_run()
    test_setup_redirect()
    test_telegram_settings()
    shutil.rmtree(TMP)
    print("Test passed")
