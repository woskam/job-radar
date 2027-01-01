"""
How cover letters are written: the rules every letter follows, plus your
own choices from profile.yaml's `letter:` section (editable on the
dashboard's Settings page) -- language, tone, length, layout, and what
to always or never mention.
"""
from matching.scorer import load_profile

LANGUAGE_NAMES = {"nl": "Dutch", "en": "English"}

LANGUAGE_CHOICES = {
    "posting": "The posting's language",
    "nl": "Always Dutch",
    "en": "Always English",
}
TONE_CHOICES = {
    "formal": "Formal",
    "neutral": "Professional, natural",
    "informal": "Informal, personal",
}
LAYOUT_CHOICES = {
    "claim_evidence": "Claim + evidence",
    "problem_solution": "Problem → solution",
    "requirements": "Their needs, my match",
    "story": "Story",
    "short": "Short (portal field or message)",
}
# What each layout looks like, shown in Settings next to the choice.
LAYOUT_SKELETONS = {
    "claim_evidence": [
        "Opening: why you're the right person for this role, in one or two sentences",
        "Evidence: 2-3 projects as a short list, each with its result",
        "Fit: how that carries over to what they ask",
        "Close: one line asking for a conversation",
    ],
    "problem_solution": [
        "Opening: the challenge the role exists for, read from the posting",
        "A time you solved something like it -- what you did and what came of it",
        "What you'd bring to their version of the problem",
        "Close: one line asking for a conversation",
    ],
    "requirements": [
        "Opening: one or two sentences on why you're applying",
        "Their 3-4 main requirements, each paired with your concrete match",
        "Close: one line asking for a conversation",
    ],
    "story": [
        "Opening: one concrete moment from a project, told in a few sentences",
        "What it shows about how you work",
        "The bridge to this role and this company",
        "Close: one line asking for a conversation",
    ],
    "short": [
        "120-150 words, no letterhead feel",
        "Why this role, your strongest piece of evidence, a line asking to talk",
    ],
}
SHORT_LAYOUT_WORDS = (120, 150)

# The one-page CV's look (letters/cv_formats.py renders them).
CV_FORMAT_CHOICES = {
    "classic": "Classic",
    "compact": "Compact",
    "modern": "Modern (two columns)",
    "ats": "ATS-safe (plain)",
}
CV_FORMAT_NOTES = {
    "classic": "One column, contact top right, projects with an accent bar, a skills table. Reads well for people and most portals.",
    "compact": "The classic look with less in it: the last ten years only, at most three bullets per role, no stretching to fill the page.",
    "modern": "A shaded sidebar with contact, skills and education next to your experience. Looks the most designed -- "
              "but automatic CV readers in application portals can mix up the two columns.",
    "ats": "No columns, tables, colours or bars; plain headings in reading order. For portals that read your CV automatically.",
}
LENGTH_RANGE = (150, 700)

DEFAULTS = {
    "language": "posting",
    "tone": "neutral",
    "length_words": 350,
    "layout": "claim_evidence",
    "cv_format": "classic",
    "always_include": [],
    "never_include": [],
    "extra_instructions": "",
    "closing_note": "",
}

TONE_RULES = {
    "formal": "Formal and polite throughout. In Dutch, address the reader as \"u\".",
    "neutral": "Professional but natural, the way {first_name} would write to someone they respect. "
               "In Dutch, use \"u\" or \"je\" the way the posting itself addresses the reader.",
    "informal": "Informal and personal, like a message to someone {first_name} would like to work with. "
                "In Dutch, use \"je\".",
}
LAYOUT_RULES = {
    "claim_evidence": (
        "Open with a claim for why {first_name} is the right candidate. Then the evidence: 2-3 projects as a "
        "short bulleted list, each with its outcome. Then a paragraph on how that carries over to what the role "
        "asks, and a one-line close asking for a conversation."
    ),
    "problem_solution": (
        "Open with the challenge this role exists to solve, as it reads from the posting (in your own words, "
        "not as commentary on the posting). Then one concrete time {first_name} solved something like it: what "
        "was done and what came of it. Then what {first_name} would bring to their version of it, and a "
        "one-line close asking for a conversation. Paragraphs only, no bullet points."
    ),
    "requirements": (
        "A one- or two-sentence opening on why {first_name} is applying. Then the 3-4 most important "
        "requirements from the posting, each as a bullet that pairs the requirement (a few words) with "
        "{first_name}'s concrete match from the CV or projects. Then a one-line close asking for a conversation."
    ),
    "story": (
        "Open with one concrete moment from a project, told in a few vivid but factual sentences. Then what "
        "it shows about how {first_name} works, then the bridge to this role and company, and a one-line close "
        "asking for a conversation. Paragraphs only, no bullet points."
    ),
    "short": (
        "A short message for an application form's text field or a LinkedIn message: no letter conventions "
        "beyond a greeting and sign-off. Why this role, the single strongest piece of evidence, and a line "
        "asking to talk. Paragraphs only, no bullet points."
    ),
}
# Settings saved before layouts existed used `structure: mixed|prose`.
LEGACY_STRUCTURE = {"mixed": "claim_evidence", "prose": "claim_evidence"}

# The rules that hold whatever the settings say.
BASE_RULES = """\
- Write the whole letter in {language_name}.
- No fluff, no em-dashes, direct and to the point.
- Slightly less "perfect" language is fine -- it should sound like {sender_name}, not like AI output.
- Use the supplied projects that best match the job posting (at most 3), not all of
  them and not the same ones by default.
- Only use facts from the CV and the projects. Never invent experience, numbers, or skills.
- Never comment on the job posting itself -- not on what it does or doesn't mention, how it's
  written, or what's missing from it. Write about the role and about {first_name}.
- If the posting names a contact person, address them by name; otherwise use a plain greeting.
- If the job posting names specific technologies/tools/platforms that aren't in the CV,
  don't just ignore them: acknowledge the closest equivalent {first_name} does have and note in
  one sentence that the transfer is straightforward. Silence on a named requirement reads
  as not having read the posting.
- If the posting emphasizes team collaboration, code review, or shared engineering
  standards (as opposed to a solo/founder-style role), include at least one concrete
  sentence about working *alongside* others as a peer/cross-functional collaborator --
  don't let the letter read as 100% lone-builder when the role isn't. But don't reach
  for team-management/leadership examples to make this point: for an
  individual-contributor posting, "I managed a team" reads as overqualified, not
  collaborative. Frame it as working with others, not leading them."""


def load_style(profile: dict | None = None) -> dict:
    """profile.yaml's `letter:` section over the defaults -- a profile from
    before this section existed simply gets the defaults."""
    profile = load_profile() if profile is None else profile
    saved = dict(profile.get("letter") or {})
    if "layout" not in saved and saved.get("structure") in LEGACY_STRUCTURE:
        saved["layout"] = LEGACY_STRUCTURE[saved["structure"]]
    style = {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS and v is not None}}
    if style["layout"] not in LAYOUT_CHOICES:
        style["layout"] = DEFAULTS["layout"]
    if style["cv_format"] not in CV_FORMAT_CHOICES:
        style["cv_format"] = DEFAULTS["cv_format"]
    style["always_include"] = [str(x) for x in style["always_include"] or []]
    style["never_include"] = [str(x) for x in style["never_include"] or []]
    return style


def letter_language(posting_text: str, style: dict | None = None) -> str:
    """'nl' or 'en': the setting, or the posting's own language. Always from
    the posting's text, never its title alone -- a Dutch posting titled
    "Programmamanager Artificial Intelligence (AI)" looks English."""
    from letters.generator import detect_language

    style = load_style() if style is None else style
    if style["language"] in LANGUAGE_NAMES:
        return style["language"]
    return detect_language(posting_text or "")


def style_guide(language: str, sender_name: str, style: dict | None = None, layout: str | None = None) -> str:
    """`layout` overrides the saved layout for one letter (the job page's
    "Not quite right?")."""
    style = load_style() if style is None else style
    if layout in LAYOUT_CHOICES:
        style = {**style, "layout": layout}
    first_name = (sender_name or "the candidate").split()[0]
    lines = [BASE_RULES.format(
        language_name=LANGUAGE_NAMES.get(language, "English"), sender_name=sender_name, first_name=first_name)]
    lines.append(f"- Tone: {TONE_RULES[style['tone']].format(first_name=first_name)}")
    lines.append(f"- Structure: {LAYOUT_RULES[style['layout']].format(first_name=first_name)}")
    if style["layout"] == "short":
        low, high = SHORT_LAYOUT_WORDS
        lines.append(f"- Length: {low}-{high} words in total.")
    else:
        words = int(style["length_words"])
        lines.append(f"- Length: about {words} words for the body of the letter "
                     f"(between {round(words * 0.85)} and {round(words * 1.15)}).")
    if style["always_include"]:
        lines.append("- Always work these in, naturally:\n" + "\n".join(f"  - {x}" for x in style["always_include"]))
    if style["never_include"]:
        lines.append("- Never mention or use:\n" + "\n".join(f"  - {x}" for x in style["never_include"]))
    if style["closing_note"].strip():
        lines.append(
            "- End the letter, after the sign-off and name, with this closing note as its own short paragraph. "
            "Keep it word for word if it is already in the letter's language; otherwise translate it faithfully. "
            "Never change or drop its links, web addresses or names:\n"
            + "\n".join(f"  {line}" for line in style["closing_note"].strip().splitlines()))
    if style["extra_instructions"].strip():
        lines.append(f"- {sender_name}'s own instructions (these win over the rules above when they conflict):\n"
                     + "\n".join(f"  {line}" for line in style["extra_instructions"].strip().splitlines()))
    return "\n".join(lines)
