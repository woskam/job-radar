"""
First start of a fresh install (cloned from GitHub, nothing configured
yet). Two things have to happen before the rest of the dashboard can even
be imported -- several letter modules read profile.yaml at import:

- profile.yaml and .env are created from their committed templates when
  missing. The template profile is only a placeholder (sender "Your Name"),
  and the template .env has DRY_RUN=true, so nothing is scraped live, paid
  for or sent until the person running it decides so.
- needs_setup() then tells the dashboard to walk them through /setup until
  their own details and CV are in place.

The CV and projects are deliberately *not* copied from their examples: a
letter written from the example CV would be a convincing-looking letter
about someone else.
"""
import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROFILE_PATH = ROOT / "profile.yaml"
PROFILE_TEMPLATE = ROOT / "profile.example.yaml"
ENV_PATH = ROOT / ".env"
ENV_TEMPLATE = ROOT / ".env.example"
CV_PATH = ROOT / "letters" / "cv.txt"
CV_TEMPLATE = ROOT / "letters" / "cv.example.txt"

PLACEHOLDER_NAMES = {"", "Your Name"}


def ensure_config_files() -> list[str]:
    """Creates profile.yaml/.env from the templates if missing. Returns the
    names of the files it created."""
    created = []
    if not PROFILE_PATH.exists() and PROFILE_TEMPLATE.exists():
        shutil.copy(PROFILE_TEMPLATE, PROFILE_PATH)
        created.append(PROFILE_PATH.name)
    if not ENV_PATH.exists() and ENV_TEMPLATE.exists():
        shutil.copy(ENV_TEMPLATE, ENV_PATH)
        os.chmod(ENV_PATH, 0o600)
        created.append(ENV_PATH.name)
    return created


def needs_setup(profile: dict) -> bool:
    """True while the essentials are still placeholders: no sender name of
    your own, or no CV (or still the example one)."""
    name = ((profile.get("sender") or {}).get("name") or "").strip()
    if name in PLACEHOLDER_NAMES:
        return True
    if not CV_PATH.exists() or not CV_PATH.read_text().strip():
        return True
    return CV_TEMPLATE.exists() and CV_PATH.read_text().strip() == CV_TEMPLATE.read_text().strip()
