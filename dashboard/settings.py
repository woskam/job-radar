"""
Everything behind the dashboard's /settings page: turning the form into
profile.yaml values (and back), writing profile.yaml and the letter
material, and the "what would this change" preview.

profile.yaml is written with ruamel.yaml's round-trip mode, not PyYAML --
a plain load+dump would throw away the explanatory comments that make the
file easy to hand-edit later (the same reason setup_wizard.py edits it by
regex). Every write keeps the previous version next to it as <name>.bak.
"""
import json
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import LiteralScalarString, ScalarString

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import requests
from dotenv import dotenv_values

from letters import letter_style, llm
from letters.generator import (
    CV_PATH_EN, CV_PATH_NL, EXAMPLE_LETTER_PATH, PROJECTS_PATH,
    build_prompt, load_cv, load_example_letter, load_projects, select_relevant_projects,
)
from matching.scorer import PROFILE_PATH, RESCORABLE_WHERE, score_breakdown

PREVIEW_EXAMPLES = 8
# Rescoring can move many jobs into 'scored' at once, and the next scheduler
# run sends one Telegram approval request per scored job.
MANY_NEW_REVIEWS = 50

LETTER_FILES = {
    "cv_en": CV_PATH_EN,
    "cv_nl": CV_PATH_NL,
    "example_letter": EXAMPLE_LETTER_PATH,
}


class SettingsError(ValueError):
    """One or more form fields can't be saved; .errors maps field -> message."""

    def __init__(self, errors: dict[str, str], entered=None):
        super().__init__("; ".join(errors.values()))
        self.errors = errors
        self.entered = entered  # what was filled in, to show the form again with it


def _yaml() -> YAML:
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.width = 4096
    return yaml


def _lines(text: str) -> list[str]:
    # A line in double quotes is taken literally, spaces included -- some
    # location markers rely on them (e.g. " us," must not match "campus,").
    values = []
    for line in text.splitlines():
        line = line.strip()
        if len(line) >= 2 and line[0] == line[-1] == '"':
            values.append(line[1:-1])
        elif line:
            values.append(line)
    return values


def _as_lines(values) -> str:
    """The reverse of _lines(): quotes a value whose spaces would otherwise be lost."""
    return "\n".join(f'"{v}"' if v != v.strip() else v for v in values or [])


def _number(errors: dict, field: str, raw: str, low: float, high: float) -> float | None:
    try:
        value = float(raw.strip().replace(",", "."))
    except ValueError:
        errors[field] = f"{field.replace('_', ' ').capitalize()} must be a number."
        return None
    if not low <= value <= high:
        errors[field] = f"{field.replace('_', ' ').capitalize()} must be between {low:g} and {high:g}."
        return None
    return int(value) if value == int(value) else value


# --- profile.yaml: search & scoring ---------------------------------------

def search_form_values(profile: dict) -> dict:
    """profile.yaml -> the strings the settings form shows."""
    weights = {k.lower(): v for k, v in (profile.get("keyword_weights") or {}).items()}
    keyword_lines = []
    for kw in profile.get("keywords") or []:
        weight = weights.get(kw.lower())
        keyword_lines.append(f"{kw}: {weight:g}" if weight is not None else kw)
    loc = profile.get("location") or {}
    scoring = profile.get("scoring") or {}
    return {
        "keywords": "\n".join(keyword_lines),
        "exclude_title_keywords": _as_lines(scoring.get("exclude_title_keywords")),
        "threshold": f"{scoring.get('threshold', 0.6):g}",
        "center": loc.get("center", ""),
        "bonus_cities": _as_lines(loc.get("bonus_cities")),
        "home_markers": _as_lines(loc.get("netherlands_markers")),
        "foreign_markers": _as_lines(loc.get("foreign_markers")),
        "outside_penalty": f"{loc.get('outside_netherlands_penalty', 0):g}",
    }


def parse_search_form(form: dict) -> dict:
    """The settings form -> the profile.yaml values it sets. Raises
    SettingsError listing every invalid field at once."""
    errors: dict[str, str] = {}

    keywords, weights = [], {}
    for line in _lines(form.get("keywords", "")):
        keyword, sep, weight = line.rpartition(":")
        if not sep:
            keyword, weight = line, ""
        keyword = keyword.strip().strip('"')
        if not keyword:
            continue
        if weight.strip():
            value = _number(errors, "keywords", weight, 0, 5)
            if value is None:
                errors["keywords"] = f'Weight in "{line}" must be a number between 0 and 5.'
                continue
            weights[keyword.lower()] = value
        keywords.append(keyword)
    if not keywords:
        errors["keywords"] = "Add at least one keyword."

    center = form.get("center", "").strip()
    if not center:
        errors["center"] = "Enter the city you're searching around."

    threshold = _number(errors, "threshold", form.get("threshold", ""), 0, 1)
    penalty = _number(errors, "outside_penalty", form.get("outside_penalty", ""), -5, 0)

    if errors:
        raise SettingsError(errors)
    return {
        "keywords": keywords,
        "keyword_weights": weights,
        "exclude_title_keywords": _lines(form.get("exclude_title_keywords", "")),
        "threshold": threshold,
        "center": center,
        "bonus_cities": _lines(form.get("bonus_cities", "")) or [center],
        "netherlands_markers": [m.lower() for m in _lines(form.get("home_markers", ""))],
        "foreign_markers": [m.lower() for m in _lines(form.get("foreign_markers", ""))],
        "outside_netherlands_penalty": penalty,
    }


def apply_search_values(profile: dict, values: dict) -> dict:
    """A copy of `profile` (a plain dict) with the search values applied --
    what load_config() would return after saving, for the preview."""
    loc = {**(profile.get("location") or {})}
    scoring = {**(profile.get("scoring") or {})}
    loc.update({k: values[k] for k in ("center", "bonus_cities", "netherlands_markers",
                                       "foreign_markers", "outside_netherlands_penalty")})
    scoring.update({"threshold": values["threshold"], "exclude_title_keywords": values["exclude_title_keywords"]})
    return {**profile, "keywords": values["keywords"], "keyword_weights": values["keyword_weights"],
            "location": loc, "scoring": scoring}


# The helpers below change profile.yaml in place, the way a person editing
# it by hand would: an unchanged value isn't touched at all, a changed one
# keeps the quoting style of what was there, and a comment stays with the
# item it was written next to. ruamel stores a comment *above* a key or
# list item on the item before it, so the comment block above the next key
# in the file always hangs off the last item -- that one moves along to
# whatever is last after the edit.

def _styled(old, value):
    if isinstance(value, str) and isinstance(old, ScalarString):
        return type(old)(value)
    return value


def _set_scalar(parent, key, value) -> None:
    old = parent.get(key)
    if old != value:
        parent[key] = _styled(old, value)


def _replace_seq(parent, key, values: list) -> None:
    seq = parent.get(key)
    if not isinstance(seq, CommentedSeq) or not len(seq):
        parent[key] = values
        return
    if list(seq) == values:
        return
    last = len(seq) - 1
    tail = seq.ca.items.get(last)
    comment_by_value = {seq[i]: c for i, c in seq.ca.items.items() if i != last and i < len(seq)}
    style = seq[0]
    del seq[:]
    seq.extend(_styled(style, v) for v in values)
    seq.ca.items.clear()
    for i, value in enumerate(values[:-1]):
        if value in comment_by_value:
            seq.ca.items[i] = comment_by_value[value]
    if tail and values:
        seq.ca.items[len(values) - 1] = tail


def _replace_map(parent, key, values: dict) -> None:
    mapping = parent.get(key)
    if not isinstance(mapping, CommentedMap) or not len(mapping):
        parent[key] = values
        return
    if dict(mapping) == values:
        return
    old_last = list(mapping)[-1]
    tail = mapping.ca.items.pop(old_last, None)
    for k in [k for k in mapping if k not in values]:
        del mapping[k]
        mapping.ca.items.pop(k, None)
    for k, v in values.items():
        if mapping.get(k) != v:
            mapping[k] = v
    if tail and len(mapping):
        mapping.ca.items[list(mapping)[-1]] = tail


def _backup(path: Path) -> None:
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))


def _write_profile(update, path: Path) -> None:
    yaml = _yaml()
    with open(path) as f:
        data = yaml.load(f)
    update(data)
    _backup(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        yaml.dump(data, f)
    tmp.replace(path)


def save_search_values(values: dict, path: Path = PROFILE_PATH) -> None:
    def update(data):
        _replace_seq(data, "keywords", values["keywords"])
        _replace_map(data, "keyword_weights", values["keyword_weights"])
        loc = data.setdefault("location", {})
        _set_scalar(loc, "center", values["center"])
        for key in ("bonus_cities", "netherlands_markers", "foreign_markers"):
            _replace_seq(loc, key, values[key])
        _set_scalar(loc, "outside_netherlands_penalty", values["outside_netherlands_penalty"])
        scoring = data.setdefault("scoring", {})
        _set_scalar(scoring, "threshold", values["threshold"])
        _replace_seq(scoring, "exclude_title_keywords", values["exclude_title_keywords"])

    _write_profile(update, path)


# --- profile.yaml: sender -------------------------------------------------

SENDER_FIELDS = ("name", "address", "email", "url")


def parse_sender_form(form: dict) -> dict:
    sender = {field: form.get(field, "").strip() for field in SENDER_FIELDS}
    errors = {}
    if not sender["name"]:
        errors["name"] = "Your name goes on every letter -- it can't be empty."
    if sender["email"] and "@" not in sender["email"]:
        errors["email"] = "That doesn't look like an email address."
    # The letterhead links it as https://<url>, so store it without a scheme.
    sender["url"] = sender["url"].removeprefix("https://").removeprefix("http://").rstrip("/")
    if errors:
        raise SettingsError(errors)
    return sender


def save_sender(sender: dict, path: Path = PROFILE_PATH) -> None:
    def update(data):
        block = data.setdefault("sender", {})
        for field in SENDER_FIELDS:
            _set_scalar(block, field, sender[field])

    _write_profile(update, path)


# --- letter material ------------------------------------------------------

def letter_form_values() -> dict:
    return {key: path.read_text() if path.exists() else "" for key, path in LETTER_FILES.items()}


def parse_letter_form(form: dict) -> dict:
    values = {key: form.get(key, "").replace("\r\n", "\n").strip() for key in LETTER_FILES}
    if not values["cv_en"]:
        raise SettingsError({"cv_en": "The letter generator needs your CV -- this can't be empty."})
    return values


def save_letter_material(values: dict) -> None:
    for key, path in LETTER_FILES.items():
        text = values[key]
        if not text and not path.exists():
            continue  # optional file (Dutch CV, example letter) left empty
        _backup(path)
        path.write_text(text + "\n" if text else "")
    if not PROJECTS_PATH.exists():
        PROJECTS_PATH.write_text("[]\n")  # the letter writer expects the file


# --- projects (letters/projects.json) ---------------------------------------
# Edited as one card per project. Field names are p-<n>-<field>; <n> only
# keeps a card's fields together (new cards get the next free number).

PROJECT_TEXT_FIELDS = ("name", "one_liner", "role", "outcome")
PROJECT_LIST_FIELDS = {"highlights": "lines", "tech_stack": "commas", "tags": "commas"}
_PROJECT_FIELD = re.compile(r"^p-(\d+)-([a-z_]+)$")


def load_project_list() -> list[dict]:
    try:
        projects = json.loads(PROJECTS_PATH.read_text()) if PROJECTS_PATH.exists() else []
    except json.JSONDecodeError:
        return []
    return [p for p in projects if isinstance(p, dict)]


def project_form_values() -> list[dict]:
    """The cards as shown: list fields as the text they're edited as."""
    cards = []
    for project in load_project_list():
        card = {field: str(project.get(field) or "") for field in ("id", *PROJECT_TEXT_FIELDS)}
        card["highlights"] = "\n".join(project.get("highlights") or [])
        card["tech_stack"] = ", ".join(project.get("tech_stack") or [])
        card["tags"] = ", ".join(project.get("tags") or [])
        cards.append(card)
    return cards


def _split_commas(text: str) -> list[str]:
    """Commas and line breaks separate items -- except a comma inside
    brackets: "Supabase (DB, auth, storage)" is one item."""
    items, current, depth = [], "", 0
    for char in text:
        depth += char in "([{"
        depth -= char in ")]}" and depth > 0
        if (char == "," and depth == 0) or char == "\n":
            items.append(current)
            current = ""
        else:
            current += char
    return items + [current]


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "project"


def parse_projects_form(form) -> tuple[list[dict], list[dict]]:
    """-> (projects to save, the cards as entered -- to show again on an
    error). Cards marked for removal, or left completely empty, are dropped.
    Fields this form doesn't know about survive, matched by id."""
    numbers = sorted({int(m.group(1)) for key in form.keys() if (m := _PROJECT_FIELD.match(key))})
    existing = {p.get("id"): p for p in load_project_list()}
    errors, cards, projects, used_ids = {}, [], [], set()
    for n in numbers:
        get = lambda field: (form.get(f"p-{n}-{field}") or "").replace("\r\n", "\n").strip()
        card = {field: get(field) for field in ("id", *PROJECT_TEXT_FIELDS, *PROJECT_LIST_FIELDS)}
        card["n"] = n
        removed = bool(form.get(f"p-{n}-remove"))
        card["removed"] = removed
        cards.append(card)
        if removed or not any(card[f] for f in (*PROJECT_TEXT_FIELDS, *PROJECT_LIST_FIELDS)):
            continue
        if not card["name"]:
            errors[f"p-{n}-name"] = "Give the project a name (or remove it)."
            continue
        project_id = card["id"] or _slug(card["name"])
        base, i = project_id, 2
        while project_id in used_ids:
            project_id, i = f"{base}-{i}", i + 1
        used_ids.add(project_id)
        project = dict(existing.get(card["id"]) or {})
        project.update({"id": project_id, **{f: card[f] for f in PROJECT_TEXT_FIELDS}})
        for field, how in PROJECT_LIST_FIELDS.items():
            parts = card[field].splitlines() if how == "lines" else _split_commas(card[field])
            project[field] = [x.strip(" -•\t") for x in parts if x.strip(" -•\t")]
        projects.append(project)
    if errors:
        raise SettingsError(errors, entered=cards)
    return projects, cards


def save_projects(projects: list[dict]) -> None:
    _backup(PROJECTS_PATH)
    tmp = PROJECTS_PATH.with_name(PROJECTS_PATH.name + ".tmp")
    tmp.write_text(json.dumps(projects, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(PROJECTS_PATH)


# --- letter style (profile.yaml's `letter:` section) -----------------------

def style_form_values(profile: dict) -> dict:
    style = letter_style.load_style(profile)
    return {**style, "always_include": _as_lines(style["always_include"]),
            "never_include": _as_lines(style["never_include"])}


def parse_style_form(form: dict) -> dict:
    errors = {}
    values = {
        "language": form.get("language", ""),
        "tone": form.get("tone", ""),
        "layout": form.get("layout", ""),
        "cv_format": form.get("cv_format", ""),
        "always_include": _lines(form.get("always_include", "")),
        "never_include": _lines(form.get("never_include", "")),
        "extra_instructions": form.get("extra_instructions", "").replace("\r\n", "\n").strip(),
        "closing_note": form.get("closing_note", "").replace("\r\n", "\n").strip(),
    }
    for field, choices in (("language", letter_style.LANGUAGE_CHOICES), ("tone", letter_style.TONE_CHOICES),
                           ("layout", letter_style.LAYOUT_CHOICES), ("cv_format", letter_style.CV_FORMAT_CHOICES)):
        if values[field] not in choices:
            errors[field] = "Pick one of the options."
    low, high = letter_style.LENGTH_RANGE
    length = _number(errors, "length_words", form.get("length_words", ""), low, high)
    if length is not None:
        values["length_words"] = int(round(length))
    if errors:
        raise SettingsError(errors)
    return values


def save_style(values: dict, path: Path = PROFILE_PATH) -> None:
    def update(data):
        if "letter" not in data or not isinstance(data.get("letter"), CommentedMap):
            data["letter"] = CommentedMap()
        block = data["letter"]
        for key in ("language", "tone", "length_words", "layout", "cv_format"):
            _set_scalar(block, key, values[key])
        if "structure" in block:  # replaced by layout
            del block["structure"]
        # Several lines of instructions stay readable in the file as a `|` block.
        for key in ("extra_instructions", "closing_note"):
            text = values.get(key, "")
            if str(block.get(key) or "").strip() != text or key not in block:
                block[key] = LiteralScalarString(text + "\n") if "\n" in text else text
        for key in ("always_include", "never_include"):
            _replace_seq(block, key, values[key])

    _write_profile(update, path)


# --- preview --------------------------------------------------------------

def preview(conn: sqlite3.Connection, current: dict, proposed: dict) -> dict:
    """How the proposed settings would change matching on the jobs that are
    open right now, without saving anything. `current`/`proposed` are full
    configs (load_config() shape)."""
    rows = conn.execute(
        f"SELECT id, title, company, location, source, status, rejected_stage, "
        f"({RESCORABLE_WHERE}) AS rescorable FROM jobs WHERE closed_at IS NULL"
    ).fetchall()
    old_threshold = current["scoring"]["threshold"]
    new_threshold = proposed["scoring"]["threshold"]

    above_old = above_new = to_review = to_reject = 0
    gained, lost = [], []
    for row in rows:
        job = {"title": row["title"], "location": row["location"], "source": row["source"]}
        old = score_breakdown(job, current)["total"]
        new = score_breakdown(job, proposed)["total"]
        was_in, is_in = old >= old_threshold, new >= new_threshold
        above_old += was_in
        above_new += is_in
        if is_in and not was_in:
            gained.append({**dict(row), "score": new})
        elif was_in and not is_in:
            lost.append({**dict(row), "score": new})
        if row["rescorable"]:
            if is_in and row["status"] == "rejected":
                to_review += 1
            elif not is_in and row["status"] != "rejected":
                to_reject += 1

    gained.sort(key=lambda j: j["score"], reverse=True)
    lost.sort(key=lambda j: j["score"])
    return {
        "open_jobs": len(rows),
        "above_old": above_old,
        "above_new": above_new,
        "gained_count": len(gained),
        "lost_count": len(lost),
        "gained": gained[:PREVIEW_EXAMPLES],
        "lost": lost[:PREVIEW_EXAMPLES],
        "to_review": to_review,
        "to_reject": to_reject,
        "many_new_reviews": to_review >= MANY_NEW_REVIEWS,
    }


# --- AI provider (.env) ---------------------------------------------------

ENV_PATH = ROOT / ".env"
AI_ENV_KEYS = ("AI_PROVIDER", "ANTHROPIC_MODEL", "ANTHROPIC_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "OPENAI_API_KEY")
SECRET_ENV_KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
_NO_SPACES = re.compile(r"^\S*$")

# A rough cover letter: the prompt is built from your real CV, projects and
# example letter plus a job description of typical length; the reply is a
# ~400-word letter plus the model's thinking, which varies a lot per job.
TYPICAL_DESCRIPTION_CHARS = 4000
TYPICAL_OUTPUT_TOKENS = 3000
CHARS_PER_TOKEN = 3.5


def ai_form_values() -> dict:
    """What the AI section shows. Keys are never sent back to the browser --
    only whether one is set, and its last four characters to recognise it."""
    env = {**dotenv_values(ENV_PATH), **{k: os.environ[k] for k in AI_ENV_KEYS if k in os.environ}}
    values = {
        "provider": env.get("AI_PROVIDER") or llm.DEFAULT_PROVIDER,
        "anthropic_model": env.get("ANTHROPIC_MODEL") or llm.DEFAULT_ANTHROPIC_MODEL,
        "openai_base_url": env.get("OPENAI_BASE_URL") or llm.DEFAULT_OPENAI_BASE_URL,
        "openai_model": env.get("OPENAI_MODEL") or "",
    }
    for key in SECRET_ENV_KEYS:
        secret = env.get(key) or ""
        values[f"{key.lower()}_hint"] = f"…{secret[-4:]}" if len(secret) > 8 else ("set" if secret else "")
    return values


def parse_ai_form(form: dict) -> dict:
    """The AI section -> the .env values it sets. An empty key field means
    "keep the stored key", so a key never has to be shown to be kept."""
    errors = {}
    provider = form.get("provider", "")
    if provider not in llm.PROVIDERS:
        errors["provider"] = "Pick a provider."
    anthropic_model = form.get("anthropic_model", "").strip()
    if anthropic_model == "other":
        anthropic_model = form.get("anthropic_model_other", "").strip()
    openai_base_url = form.get("openai_base_url", "").strip().rstrip("/")
    openai_model = form.get("openai_model", "").strip()

    if provider == "anthropic" and not anthropic_model:
        errors["anthropic_model"] = "Pick a model."
    if provider == "openai_compatible":
        if not openai_base_url.startswith(("http://", "https://")):
            errors["openai_base_url"] = "Enter the server's address, starting with http:// or https://."
        if not openai_model:
            errors["openai_model"] = "Enter the model name the server knows it by."

    values = {
        "AI_PROVIDER": provider,
        "ANTHROPIC_MODEL": anthropic_model,
        "OPENAI_BASE_URL": openai_base_url,
        "OPENAI_MODEL": openai_model,
    }
    for key in SECRET_ENV_KEYS:
        secret = form.get(key.lower(), "").strip()
        if secret:
            values[key] = secret
    for key, value in values.items():
        if not _NO_SPACES.match(value):
            errors[key.lower()] = "This can't contain spaces or line breaks."
    if errors:
        raise SettingsError(errors)
    return values


def save_env(values: dict, path: Path = ENV_PATH) -> None:
    """Sets KEY=value lines in .env, leaving every other line (and comment)
    as it is; keys not there yet are added at the end. No .bak here -- a
    copy would just be one more file holding your API keys. The file is
    kept readable by its owner only."""
    lines = path.read_text().splitlines() if path.exists() else []
    remaining = dict(values)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if key in remaining:
            lines[i] = f"{key}={remaining.pop(key)}"
    if remaining:
        lines += ["", "# AI provider -- set from the dashboard's Settings page."]
        lines += [f"{key}={value}" for key, value in remaining.items()]
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    tmp.replace(path)


def letter_cost_estimate() -> dict | None:
    """A rough cost for one cover letter with the configured model, from the
    size of a prompt built from your own CV, projects and example letter."""
    try:
        projects = load_projects()
        job = {"title": "Example role", "company": "Example company", "description": "x" * TYPICAL_DESCRIPTION_CHARS}
        example = load_example_letter() if EXAMPLE_LETTER_PATH.exists() else ""
        system, user = build_prompt(job, load_cv(), select_relevant_projects(job, projects), example, "en")
    except (OSError, ValueError, KeyError):
        return None
    input_tokens = int((len(system) + len(user)) / CHARS_PER_TOKEN)
    cost = llm.estimate_cost(input_tokens, TYPICAL_OUTPUT_TOKENS)
    if cost is None:
        return None
    return {"cost": cost, "input_tokens": input_tokens, "output_tokens": TYPICAL_OUTPUT_TOKENS}


# --- Telegram (.env) ------------------------------------------------------

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
_TELEGRAM_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")


def telegram_form_values() -> dict:
    env = {**dotenv_values(ENV_PATH), **{k: os.environ[k] for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID") if k in os.environ}}
    token = env.get("TELEGRAM_BOT_TOKEN") or ""
    return {"token_hint": f"…{token[-4:]}" if token else "", "chat_id": env.get("TELEGRAM_CHAT_ID") or ""}


def parse_telegram_form(form: dict) -> dict:
    """An empty token field keeps the stored token, as with the AI keys."""
    errors, values = {}, {}
    token = form.get("telegram_bot_token", "").strip()
    if token:
        if not _TELEGRAM_TOKEN_RE.match(token):
            errors["telegram_bot_token"] = "That doesn't look like a bot token (digits, a colon, then letters and digits)."
        values["TELEGRAM_BOT_TOKEN"] = token
    chat_id = form.get("telegram_chat_id", "").strip()
    if chat_id and not re.fullmatch(r"-?\d+", chat_id):
        errors["telegram_chat_id"] = "A chat ID is a number."
    values["TELEGRAM_CHAT_ID"] = chat_id
    if errors:
        raise SettingsError(errors)
    return values


def _telegram(token: str, method: str, **params) -> dict:
    # Errors are reported without the exception text: the request URL in it
    # contains the bot token, which must not end up on the page.
    try:
        return requests.get(TELEGRAM_API.format(token=token, method=method), params=params, timeout=15).json()
    except (requests.exceptions.RequestException, ValueError):
        return {"ok": False, "unreachable": True}


def _token_problem(reply: dict) -> str:
    if reply.get("unreachable"):
        return "Couldn't reach Telegram -- check the internet connection."
    return f"Telegram didn't accept the token ({reply.get('description')})."


def check_telegram(token: str, chat_id: str) -> dict:
    """getMe + getChat: confirms the token and that the bot can reach the
    chat, without sending anything."""
    if not token:
        return {"ok": False, "message": "No bot token is set."}
    me = _telegram(token, "getMe")
    if not me.get("ok"):
        return {"ok": False, "message": _token_problem(me)}
    bot = f"@{me['result'].get('username')}"
    if not chat_id:
        return {"ok": False, "message": f"The token works ({bot}), but there's no chat ID yet -- use Find my chat ID."}
    chat = _telegram(token, "getChat", chat_id=chat_id)
    if not chat.get("ok"):
        return {"ok": False, "message": f"The token works ({bot}), but it can't reach chat {chat_id} -- send the bot a message first."}
    name = chat["result"].get("first_name") or chat["result"].get("title") or chat_id
    return {"ok": True, "message": f"Ready: {bot} can message {name}."}


def find_telegram_chats(token: str) -> dict:
    """Lists the chats that recently messaged the bot. getUpdates without an
    offset only reads -- it doesn't mark anything as handled, so it can't
    take a reply away from approval_worker.py."""
    if not token:
        return {"ok": False, "message": "Enter the bot token first."}
    updates = _telegram(token, "getUpdates")
    if not updates.get("ok"):
        return {"ok": False, "message": _token_problem(updates)}
    chats = {}
    for update in updates.get("result", []):
        message = update.get("message") or update.get("callback_query", {}).get("message") or {}
        chat = message.get("chat") or {}
        if chat.get("id") is not None:
            name = " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")])) or chat.get("title") or ""
            chats[chat["id"]] = {"id": chat["id"], "name": name or "(no name)"}
    if not chats:
        return {"ok": False, "message": "No messages found. Send your bot a message in Telegram (anything), then try again. "
                                        "If the approval worker is already running, it may have picked the message up first -- send another."}
    return {"ok": True, "message": "These chats recently messaged your bot; copy yours into Chat ID:", "chats": list(chats.values())}
