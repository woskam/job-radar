"""
The one-page CV's alternative formats, picked in Settings -> Letter style ->
CV format (profile.yaml `letter.cv_format`):

- classic  -- letters/cv_short_builder.py's own layout (not in this module).
- compact  -- the classic layout with less in it: see compact_data().
- modern   -- a shaded sidebar (contact, skills, education) beside the
              experience and projects. Two columns, so an ATS parser may read
              them in the wrong order -- the Settings page says so.
- ats      -- one column in reading order, black text, no tables, borders,
              bars or colour: what application-portal parsers handle best.

All of them render the same data (cv_short.yaml, or a job's tailored
variant), so switching formats never changes what the CV says.
"""

import re
from datetime import date

from letters.document_style import MUTED_RGB, SENDER, docx_add_inline_runs, pdf_write_inline

CV_FORMATS = ("classic", "compact", "modern", "ats")
COMPACT_MAX_BULLETS = 3
COMPACT_YEARS = 10
SIDEBAR_FILL = (238, 241, 244)
CURRENT_MARKERS = re.compile(r"present|heden|now|nu\b|current", re.I)

CONTACT_TITLE = {"en": "CONTACT", "nl": "CONTACT"}
PROFILE_TITLE = {"en": "PROFILE", "nl": "PROFIEL"}


def _ends_before(dates: str, cutoff_year: int) -> bool:
    if CURRENT_MARKERS.search(dates or ""):
        return False
    years = [int(y) for y in re.findall(r"\b(19\d\d|20\d\d)\b", dates or "")]
    return bool(years) and max(years) < cutoff_year


def compact_data(data: dict, today: date | None = None) -> dict:
    """The last ten years only, at most three bullets per role."""
    cutoff = (today or date.today()).year - COMPACT_YEARS
    data = dict(data)
    experience = [e for e in data.get("experience", []) if not _ends_before(e.get("dates", ""), cutoff)]
    # Never drop every role -- a CV without experience is worse than an old one.
    experience = experience or data.get("experience", [])[:1]
    data["experience"] = [{**e, "bullets": e.get("bullets", [])[:COMPACT_MAX_BULLETS]} for e in experience]
    data["compact_experience"] = [
        e for e in data.get("compact_experience", []) if not _ends_before(e.get("dates", ""), cutoff)
    ]
    return data


def _contact_lines() -> list[str]:
    from letters.cv_short_builder import _city_from_address

    return [_city_from_address(SENDER["address"]), SENDER["email"], SENDER["url"]]


def _projects_title(titles: dict, data: dict) -> str:
    suffix = data.get("projects_heading_suffix")
    return f"{titles['projects']} — {suffix}" if suffix else titles["projects"]


def _plain(text: str) -> str:
    # "**bold**" / "[text](url)" -> "bold" / "text (url)": ATS output shows
    # links as readable text instead of hiding the address behind a click.
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", text)
    return text.replace("**", "")


# ---------------------------------------------------------------- PDF


def build_modern_pdf(language: str, font_family: str, data: dict):
    from fpdf import FPDF
    from fpdf.enums import XPos, YPos

    from letters.cv_short_builder import ACCENT_RGB, SECTION_TITLES, _ensure_space, _sanitize_for_pdf

    data = _sanitize_for_pdf(data)
    titles = SECTION_TITLES.get(language, SECTION_TITLES["en"])
    sidebar_w = 64
    pad = 7

    class ModernPDF(FPDF):
        def header(self):
            self.set_fill_color(*SIDEBAR_FILL)
            self.rect(0, 0, sidebar_w, self.h, style="F")

    pdf = ModernPDF()
    pdf.core_fonts_encoding = "cp1252"
    pdf.set_auto_page_break(False)
    pdf.add_page()

    # Sidebar: name, tagline, contact, then the skills/education table rows.
    pdf.set_margins(left=pad, top=12, right=pdf.w - sidebar_w + pad)
    pdf.set_y(14)
    pdf.set_font(font_family, "B", 17)
    pdf.set_text_color(0, 0, 0)
    pdf.multi_cell(0, 7.5, SENDER["name"].upper(), align="L", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(1.5)
    pdf.set_font(font_family, "B", 8)
    pdf.set_text_color(*ACCENT_RGB)
    pdf.multi_cell(0, 4.2, data["tagline"], align="L", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    def side_heading(text: str) -> None:
        pdf.ln(5)
        pdf.set_font(font_family, "B", 8.5)
        pdf.set_text_color(*MUTED_RGB)
        pdf.cell(0, 5, text, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_draw_color(*MUTED_RGB)
        pdf.set_line_width(0.2)
        pdf.line(pad, pdf.get_y(), sidebar_w - pad, pdf.get_y())
        pdf.ln(1.5)

    side_heading(CONTACT_TITLE.get(language, "CONTACT"))
    pdf.set_font(font_family, "", 8.5)
    pdf.set_text_color(0, 0, 0)
    for line in _contact_lines():
        pdf.multi_cell(0, 4.4, line, align="L", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    for row in data["skills_table"]:
        side_heading(row["label"])
        pdf.set_font(font_family, "", 8.5)
        pdf.set_text_color(0, 0, 0)
        # "A · B · C" reads better as a list in a narrow column.
        items = [part.strip() for part in row["text"].split("·")] if "·" in row["text"] else [row["text"]]
        for item in items:
            pdf.multi_cell(0, 4.4, item, align="L", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    # Main column.
    main_x = sidebar_w + 8
    pdf.set_margins(left=main_x, top=12, right=14)
    pdf.set_auto_page_break(True, margin=12)
    pdf.set_y(14)
    width = pdf.w - pdf.r_margin - main_x

    def heading(text: str) -> None:
        _ensure_space(pdf, 16)
        pdf.ln(3)
        pdf.set_font(font_family, "B", 10.5)
        pdf.set_text_color(*ACCENT_RGB)
        pdf.cell(0, 5.5, text, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.ln(1)

    heading(PROFILE_TITLE.get(language, "PROFILE"))
    pdf.set_text_color(0, 0, 0)
    pdf.set_font(font_family, "", 9.5)
    pdf.write(4.8, data["pitch_plain"])
    pdf.set_font(font_family, "I", 9.5)
    pdf.write(4.8, data["pitch_italic"])
    pdf.ln(6)

    def entry(title: str, company: str, dates: str) -> None:
        _ensure_space(pdf, 14)
        pdf.set_font(font_family, "B", 10)
        pdf.set_text_color(0, 0, 0)
        pdf.multi_cell(0, 5, title, align="L", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_font(font_family, "", 8.5)
        pdf.set_text_color(*MUTED_RGB)
        pdf.cell(0, 4.4, f"{company}  ·  {dates}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_text_color(0, 0, 0)

    heading(titles["experience"])
    for item in data["experience"]:
        entry(item["title"], item["company"], item["dates"])
        for bullet in item["bullets"]:
            pdf.set_font(font_family, "", 9.5)
            pdf.cell(4, 4.7, "•")
            pdf.set_left_margin(main_x + 4)
            pdf_write_inline(pdf, bullet, font_family, 9.3, 4.7)
            pdf.ln(4.7)
            pdf.set_left_margin(main_x)
        pdf.ln(2)
    for item in data.get("compact_experience", []):
        entry(item["title"], item["company"], item["dates"])
        pdf_write_inline(pdf, item["description"], font_family, 9.3, 4.7)
        pdf.ln(6.5)

    heading(_projects_title(titles, data))
    for project in data["projects"]:
        _ensure_space(pdf, 14)
        pdf.set_font(font_family, "B", 10)
        pdf.set_text_color(0, 0, 0)
        pdf.cell(0, 5, project["name"], new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_font(font_family, "", 7.5)
        pdf.set_text_color(*MUTED_RGB)
        pdf.multi_cell(width, 4, project["tech"], align="L", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_text_color(0, 0, 0)
        pdf_write_inline(pdf, project["description"], font_family, 9.3, 4.7)
        pdf.ln(6.5)
    return pdf


def build_ats_pdf(language: str, font_family: str, data: dict):
    from fpdf import FPDF
    from fpdf.enums import XPos, YPos

    from letters.cv_short_builder import SECTION_TITLES, _ensure_space, _sanitize_for_pdf

    data = _sanitize_for_pdf(data)
    titles = SECTION_TITLES.get(language, SECTION_TITLES["en"])
    pdf = FPDF()
    pdf.core_fonts_encoding = "cp1252"
    pdf.set_margins(left=16, top=12, right=16)
    pdf.set_auto_page_break(True, margin=12)
    pdf.add_page()
    pdf.set_text_color(0, 0, 0)

    def line(text: str, style: str = "", size: float = 9.5, height: float = 4.6) -> None:
        pdf.set_font(font_family, style, size)
        pdf.multi_cell(0, height, text, align="L", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    line(SENDER["name"], "B", 16, 8)
    line(data["tagline"], "", 10)
    line(" | ".join(_contact_lines()), "", 10)
    pdf.ln(3)

    def heading(text: str) -> None:
        _ensure_space(pdf, 15)
        pdf.ln(3)
        line(text.upper(), "B", 10.5, 5.5)

    heading(PROFILE_TITLE.get(language, "PROFILE"))
    line(data["pitch_plain"] + data["pitch_italic"])

    heading(titles["experience"])
    for item in data["experience"]:
        _ensure_space(pdf, 15)
        line(f"{item['title']}, {item['company']}", "B")
        line(item["dates"])
        for bullet in item["bullets"]:
            line(f"• {_plain(bullet)}")
        pdf.ln(1.5)
    for item in data.get("compact_experience", []):
        _ensure_space(pdf, 15)
        line(f"{item['title']}, {item['company']}", "B")
        line(item["dates"])
        line(_plain(item["description"]))
        pdf.ln(2)

    heading(_projects_title(titles, data))
    for project in data["projects"]:
        _ensure_space(pdf, 15)
        line(project["name"], "B")
        line(_plain(project["description"]))
        line(f"{'Technologie' if language == 'nl' else 'Technology'}: {project['tech']}")
        pdf.ln(2)

    heading(titles["skills"])
    for row in data["skills_table"]:
        line(f"{row['label'].capitalize()}: {row['text']}")
    return pdf


# ---------------------------------------------------------------- DOCX


def _shade_cell(cell, rgb: tuple) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), "%02X%02X%02X" % rgb)
    cell._tc.get_or_add_tcPr().append(shd)


def build_modern_docx(language: str, font_name: str, data: dict):
    from docx import Document
    from docx.shared import Mm, Pt, RGBColor

    from letters.cv_short_builder import ACCENT_RGB, SECTION_TITLES, _strip_table_borders

    titles = SECTION_TITLES.get(language, SECTION_TITLES["en"])
    muted, accent = RGBColor(*MUTED_RGB), RGBColor(*ACCENT_RGB)
    doc = Document()
    doc.styles["Normal"].font.name = font_name
    doc.styles["Normal"].font.size = Pt(9.5)
    section = doc.sections[0]
    section.left_margin = section.right_margin = Mm(12)
    section.top_margin = section.bottom_margin = Mm(12)
    usable = section.page_width - section.left_margin - section.right_margin

    table = doc.add_table(rows=1, cols=2)
    table.autofit = False
    _strip_table_borders(table)
    side, main = table.cell(0, 0), table.cell(0, 1)
    side.width = int(usable * 0.32)
    main.width = usable - int(usable * 0.32)
    _shade_cell(side, SIDEBAR_FILL)

    def add(cell, text="", bold=False, size=9.5, color=None, italic=False, first=False):
        p = cell.paragraphs[0] if first else cell.add_paragraph()
        if text:
            run = p.add_run(text)
            run.bold, run.italic = bold, italic
            run.font.name = font_name
            run.font.size = Pt(size)
            if color is not None:
                run.font.color.rgb = color
        return p

    add(side, SENDER["name"].upper(), bold=True, size=16, first=True)
    add(side, data["tagline"], bold=True, size=8, color=accent)
    add(side, CONTACT_TITLE.get(language, "CONTACT"), bold=True, size=8.5, color=muted).paragraph_format.space_before = Pt(10)
    for line in _contact_lines():
        add(side, line, size=8.5)
    for row in data["skills_table"]:
        add(side, row["label"], bold=True, size=8.5, color=muted).paragraph_format.space_before = Pt(10)
        items = [part.strip() for part in row["text"].split("·")] if "·" in row["text"] else [row["text"]]
        for item in items:
            add(side, item, size=8.5)

    def heading(text, first=False):
        p = add(main, text, bold=True, size=10.5, color=accent, first=first)
        p.paragraph_format.space_before = Pt(0 if first else 10)

    heading(PROFILE_TITLE.get(language, "PROFILE"), first=True)
    p = add(main, data["pitch_plain"])
    run = p.add_run(data["pitch_italic"])
    run.italic, run.font.name, run.font.size = True, font_name, Pt(9.5)

    heading(titles["experience"])
    for item in data["experience"]:
        add(main, item["title"], bold=True, size=10).paragraph_format.space_before = Pt(5)
        add(main, f"{item['company']}  ·  {item['dates']}", size=8.5, color=muted)
        for bullet in item["bullets"]:
            p = add(main, "• ")
            docx_add_inline_runs(p, bullet, font_name, size=9.5)
    for item in data.get("compact_experience", []):
        add(main, item["title"], bold=True, size=10).paragraph_format.space_before = Pt(5)
        add(main, f"{item['company']}  ·  {item['dates']}", size=8.5, color=muted)
        docx_add_inline_runs(add(main), item["description"], font_name, size=9.5)

    heading(_projects_title(titles, data))
    for project in data["projects"]:
        add(main, project["name"], bold=True, size=10).paragraph_format.space_before = Pt(5)
        add(main, project["tech"], size=7.5, color=muted)
        docx_add_inline_runs(add(main), project["description"], font_name, size=9.5)
    return doc


def build_ats_docx(language: str, font_name: str, data: dict):
    from docx import Document
    from docx.shared import Pt

    from letters.cv_short_builder import SECTION_TITLES

    titles = SECTION_TITLES.get(language, SECTION_TITLES["en"])
    doc = Document()
    doc.styles["Normal"].font.name = font_name
    doc.styles["Normal"].font.size = Pt(10.5)

    def para(text: str, bold: bool = False, size: float | None = None, before: float = 0):
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(2)
        p.paragraph_format.space_before = Pt(before)
        run = p.add_run(text)
        run.bold = bold
        run.font.name = font_name
        if size:
            run.font.size = Pt(size)
        return p

    para(SENDER["name"], bold=True, size=16)
    para(data["tagline"])
    para(" | ".join(_contact_lines()))

    def heading(text: str) -> None:
        para(text.upper(), bold=True, size=12, before=12)

    heading(PROFILE_TITLE.get(language, "PROFILE"))
    para(data["pitch_plain"] + data["pitch_italic"])

    heading(titles["experience"])
    for item in data["experience"]:
        para(f"{item['title']}, {item['company']}", bold=True, before=6)
        para(item["dates"])
        for bullet in item["bullets"]:
            para(f"• {_plain(bullet)}")
    for item in data.get("compact_experience", []):
        para(f"{item['title']}, {item['company']}", bold=True, before=6)
        para(item["dates"])
        para(_plain(item["description"]))

    heading(_projects_title(titles, data))
    for project in data["projects"]:
        para(project["name"], bold=True, before=6)
        para(_plain(project["description"]))
        para(f"{'Technologie' if language == 'nl' else 'Technology'}: {project['tech']}")

    heading(titles["skills"])
    for row in data["skills_table"]:
        para(f"{row['label'].capitalize()}: {row['text']}")
    return doc
