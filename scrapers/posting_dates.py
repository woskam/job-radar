"""
Turns the posting date an ATS gives into 'YYYY-MM-DD' (stored as
jobs.posted_at and shown in the dashboard's lists). Every source spells it
differently -- ISO timestamps, epoch seconds or milliseconds, "2026-01-15
10:00:00 UTC", or Workday's "Posted 3 Days Ago" -- and anything unreadable
simply gives None: the dashboard then shows when Job Radar first saw it.
"""

import re
from datetime import date, datetime, timedelta, timezone

WORKDAY_RELATIVE = re.compile(r"posted\s+(today|yesterday|(\d+)\s+days?\s+ago)", re.I)


def to_date(value, today: date | None = None) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
        number = float(value)
        if number > 1e11:  # milliseconds
            number /= 1000
        try:
            return datetime.fromtimestamp(number, tz=timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    relative = WORKDAY_RELATIVE.search(text)
    if relative:
        # "Posted 30+ Days Ago" deliberately doesn't match: no real date in it.
        today = today or date.today()
        word = relative.group(1).lower()
        days = 0 if word == "today" else 1 if word == "yesterday" else int(relative.group(2))
        return (today - timedelta(days=days)).isoformat()
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        try:
            return date(*map(int, match.groups())).isoformat()
        except ValueError:
            return None
    return None
