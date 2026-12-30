"""
How cover letters are written: the rules every letter follows, plus your
own choices from profile.yaml's `letter:` section (editable on the
dashboard's Settings page) -- language, tone, length, structure, and what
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
STRUCTURE_CHOICES = {
    "mixed": "Paragraphs, with the projects as a short list",
    "prose": "Paragraphs only, no bullet points",
}
LENGTH_RANGE = (150, 700)

DEFAULTS = {
    "language": "posting",
    "tone": "neutral",
    "length_words": 350,
    "structure": "mixed",
    "always_include": [],
    "never_include": [],
    "extra_instructions": "",
}

TONE_RULES = {
    "formal": "Formal and polite throughout. In Dutch, address the reader as \"u\".",
    "neutral": "Professional but natural, the way {first_name} would write to someone they respect. "
               "In Dutch, use \"u\" or \"je\" the way the posting itself addresses the reader.",
    "informal": "Informal and personal, like a message to someone {first_name} would like to work with. "
                "In Dutch, use \"je\".",
}
STRUCTURE_RULES = {
    "mixed": "Paragraphs, with the project evidence as a short list of 2-3 bullet points.",
    "prose": "Paragraphs only -- no bullet points or lists anywhere.",
}

# The rules that hold whatever the settings say.
BASE_RULES = """\
- Write the whole letter in {language_name}.
- No fluff, no em-dashes, direct and to the point.
- Slightly less "perfect" language is fine -- it should sound like {sender_name}, not like AI output.
- Open with a claim for why {first_name} is the right candidate, followed by evidence from the projects.
- Use 2-3 of the supplied projects, not all of them -- pick the ones that best match
  the job posting, not the same ones by default.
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
    saved = profile.get("letter") or {}
    style = {**DEFAULTS, **{k: v for k, v in saved.items() if k in DEFAULTS and v is not None}}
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


def style_guide(language: str, sender_name: str, style: dict | None = None) -> str:
    style = load_style() if style is None else style
    first_name = (sender_name or "the candidate").split()[0]
    lines = [BASE_RULES.format(
        language_name=LANGUAGE_NAMES.get(language, "English"), sender_name=sender_name, first_name=first_name)]
    lines.append(f"- Tone: {TONE_RULES[style['tone']].format(first_name=first_name)}")
    lines.append(f"- Structure: {STRUCTURE_RULES[style['structure']]}")
    words = int(style["length_words"])
    lines.append(f"- Length: about {words} words for the body of the letter "
                 f"(between {round(words * 0.85)} and {round(words * 1.15)}).")
    if style["always_include"]:
        lines.append("- Always work these in, naturally:\n" + "\n".join(f"  - {x}" for x in style["always_include"]))
    if style["never_include"]:
        lines.append("- Never mention or use:\n" + "\n".join(f"  - {x}" for x in style["never_include"]))
    if style["extra_instructions"].strip():
        lines.append(f"- {sender_name}'s own instructions (these win over the rules above when they conflict):\n"
                     + "\n".join(f"  {line}" for line in style["extra_instructions"].strip().splitlines()))
    return "\n".join(lines)
