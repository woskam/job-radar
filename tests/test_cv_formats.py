"""
The four one-page CV formats: every format renders the whole CV (checked by
reading the text back out of the PDF, as check_cv_ats_safety.py does), the
ATS format has no tables, compact trims old roles and long bullet lists, and
the dashboard downloads follow the Settings default or a ?format= override.
"""
import io
import os
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp())
os.environ["JOB_RADAR_DB_PATH"] = str(TMP / "test.db")
os.environ["DRY_RUN"] = "true"

from check_cv_ats_safety import check_data, extract_pdf_text
from dashboard.app import app
from letters import cv_formats
from letters.cv_short_builder import build_short_cv_docx, build_short_cv_pdf

for key in ("HUB_URL", "HUB_PUSH_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
    os.environ.pop(key, None)

EXAMPLE = yaml.safe_load((ROOT / "letters" / "cv_short.example.yaml").read_text())
EXAMPLE["experience"][0]["bullets"] += ["Fourth thing done", "Fifth thing done"]
EXAMPLE["compact_experience"].append(
    {"title": "Old Job", "company": "Old Co", "description": "Long ago", "dates": "1998 — 2004"}
)


def test_every_format_keeps_all_content():
    for fmt in cv_formats.CV_FORMATS:
        assert check_data(EXAMPLE, "en", fmt) == [], fmt
        doc = build_short_cv_docx(data=EXAMPLE, cv_format=fmt)
        text = "\n".join(p.text for p in doc.paragraphs) + "".join(
            c.text for t in doc.tables for row in t.rows for c in row.cells
        )
        assert "Previous Company" in text, fmt


def test_ats_has_no_tables_and_modern_has_two_columns():
    assert build_short_cv_docx(data=EXAMPLE, cv_format="ats").tables == []
    assert len(build_short_cv_docx(data=EXAMPLE, cv_format="modern").tables[0].columns) == 2
    text = extract_pdf_text(bytes(build_short_cv_pdf(data=EXAMPLE, cv_format="ats").output()))
    assert "experience" in text and "technology:" in text


def test_compact_trims():
    data = cv_formats.compact_data(EXAMPLE, today=date(2026, 12, 30))
    assert len(data["experience"][0]["bullets"]) == 3
    assert [e["title"] for e in data["compact_experience"]] == ["Job Title"]  # "YEAR — YEAR" has no year: kept
    assert cv_formats._ends_before("2010 — 2015", 2016) and not cv_formats._ends_before("2010 — present", 2016)
    # Never every role dropped.
    old = {**EXAMPLE, "experience": [{**EXAMPLE["experience"][0], "dates": "1990 — 1995"}]}
    assert len(cv_formats.compact_data(old)["experience"]) == 1


def test_download_routes():
    client = app.test_client()
    if not (ROOT / "letters" / "cv_short.yaml").exists():
        return
    resp = client.get("/cv/download.pdf?variant=short&format=modern&inline=1")
    assert resp.status_code == 200 and "attachment" not in resp.headers.get("Content-Disposition", "")
    resp = client.get("/cv/download.docx?variant=short&format=ats")
    assert resp.status_code == 200 and "attachment" in resp.headers["Content-Disposition"]
    page = client.get("/cv?variant=short").get_data(as_text=True)
    assert 'name="format"' in page and "(default)" in page


if __name__ == "__main__":
    test_every_format_keeps_all_content()
    test_ats_has_no_tables_and_modern_has_two_columns()
    test_compact_trims()
    test_download_routes()
    shutil.rmtree(TMP)
    print("Test passed")
