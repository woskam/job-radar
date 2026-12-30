import json
import re
import time
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup
from scrapers.posting_dates import to_date

# Identifies us honestly -- this scraper only reads what a site publishes for
# crawlers (sitemap.xml + schema.org JobPosting, the data Google for Jobs
# reads), so there's nothing to pretend about.
USER_AGENT = "JobRadar/1.0 (+https://12getajob.com)"
SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
LD_JSON_RE = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
MAX_DESCRIPTION_CHARS = 6000


def parse_sitemap(xml: str) -> tuple[list[str], list[str]]:
    """
    Returns (child_sitemaps, page_urls) -- a sitemap index lists further
    sitemaps, a regular sitemap lists pages; either list is empty for the
    other kind.
    """
    root = ET.fromstring(xml)
    locs = [el.text.strip() for el in root.iter(f"{SITEMAP_NS}loc") if el.text]
    if root.tag == f"{SITEMAP_NS}sitemapindex":
        return locs, []
    return [], locs


def job_ids_from_urls(urls: list[str], id_regex: str) -> dict[str, str]:
    """external_id -> job page URL, for every URL that matches id_regex (its first group is the id)."""
    pattern = re.compile(id_regex)
    found = {}
    for url in urls:
        m = pattern.search(url)
        if m:
            found.setdefault(m.group(1), url)
    return found


def _place_text(place: dict) -> str | None:
    address = place.get("address") or {}
    if isinstance(address, str):
        return address or None
    country = address.get("addressCountry")
    if isinstance(country, dict):
        country = country.get("name")
    parts = [address.get("addressLocality"), country]
    return ", ".join(p for p in parts if p) or None


def parse_job_posting(html: str, external_id: str, url: str, source: str) -> dict | None:
    posting = None
    for match in LD_JSON_RE.finditer(html):
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        for item in data if isinstance(data, list) else data.get("@graph", [data]):
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                posting = item
                break
        if posting:
            break
    if not posting:
        return None

    places = posting.get("jobLocation") or []
    if isinstance(places, dict):
        places = [places]
    locations = [text for text in (_place_text(p) for p in places) if text]
    if posting.get("jobLocationType") == "TELECOMMUTE":
        locations.append("Remote")

    description = BeautifulSoup(posting.get("description") or "", "lxml").get_text(separator="\n", strip=True)

    return {
        "source": source,
        "external_id": external_id,
        "title": posting.get("title"),
        "company": source,
        "location": "; ".join(dict.fromkeys(locations)) or None,
        "url": posting.get("url") or url,
        "posted_at": to_date(posting.get("datePosted")),
        "description": description[:MAX_DESCRIPTION_CHARS] or None,
    }


def _get(url: str) -> str:
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=20)
    resp.raise_for_status()
    return resp.text


def fetch_job_index(sitemap_url: str, id_regex: str, child_contains: str | None = None) -> dict[str, str]:
    """
    Every job currently listed in the site's sitemap, as external_id -> URL.
    Follows a sitemap index one level down; `child_contains` picks which
    child sitemaps to read (e.g. "-en.xml" when the site lists the same jobs
    once per language).
    """
    children, urls = parse_sitemap(_get(sitemap_url))
    for child in children:
        if child_contains is None or child_contains in child:
            urls += parse_sitemap(_get(child))[1]
    return job_ids_from_urls(urls, id_regex)


def fetch_new_jobs(index: dict[str, str], known_ids: set[str], source: str,
                   max_new: int, delay: float) -> tuple[list[dict], list[str]]:
    """
    Job pages for ids not seen before, at most max_new per call -- the first
    fill of a large site is spread over several cycles instead of hundreds
    of page loads in one go. Returns (jobs, errors); one broken page is
    reported, not raised, so it can't hold up the rest.
    """
    jobs, errors = [], []
    for external_id in [i for i in index if i not in known_ids][:max_new]:
        url = index[external_id]
        time.sleep(delay)
        try:
            job = parse_job_posting(_get(url), external_id, url, source)
        except requests.exceptions.RequestException as exc:
            errors.append(f"{url}: network error: {exc}")
            continue
        if job is None:
            errors.append(f"{url}: no schema.org JobPosting found")
            continue
        jobs.append(job)
    return jobs, errors
