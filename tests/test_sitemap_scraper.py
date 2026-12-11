import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scrapers.sitemap_scraper import job_ids_from_urls, parse_job_posting, parse_sitemap

SAMPLE_DIR = ROOT / "tests" / "sample_data"

# Real (unmodified) snapshots from careers.nike.com, fetched 2026-12-11:
# - sitemap_index_nike.xml: https://careers.nike.com/sitemap.xml, an index
#   with one child sitemap per language (plus sitemap-content.xml)
# - sitemap_nike_en.xml: the "-en" child, one <url> per open job (955)
# - sitemap_nike_job.html: one of those job pages, with its schema.org
#   JobPosting block (R-97901, Shanghai)
ID_REGEX = r"/job/(R-\d+)$"


if __name__ == "__main__":
    children, pages = parse_sitemap((SAMPLE_DIR / "sitemap_index_nike.xml").read_text())
    assert not pages, "a sitemap index lists sitemaps, not pages"
    assert any(c.endswith("-en.xml") for c in children), children

    children, pages = parse_sitemap((SAMPLE_DIR / "sitemap_nike_en.xml").read_text())
    assert not children
    index = job_ids_from_urls(pages, ID_REGEX)
    assert len(index) >= 500, f"expected hundreds of jobs, got {len(index)}"
    assert index["R-97901"] == "https://careers.nike.com/product-line-manager-ii-apparel-local-creation-gc/job/R-97901"

    url = index["R-97901"]
    job = parse_job_posting((SAMPLE_DIR / "sitemap_nike_job.html").read_text(), "R-97901", url, "Nike")
    assert job is not None, "fixture must contain a schema.org JobPosting"
    assert job["external_id"] == "R-97901"
    assert job["source"] == job["company"] == "Nike"
    assert job["title"] == "Product Line Manager II, Apparel, Local Creation GC", job["title"]
    assert job["location"] and "Shanghai" in job["location"], job["location"]
    assert job["url"] == url
    assert job["description"] and "<" not in job["description"][:200], "description must be plain text"

    assert parse_job_posting("<html>no structured data</html>", "x", url, "Nike") is None

    print(f"{len(index)} jobs in the sitemap; parsed: {job['title']} | {job['location']}")
    print("Test passed")
