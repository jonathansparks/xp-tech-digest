"""Read publishers' sitemaps for the backfill (Stage 6).

A sitemap is an XML list of a site's pages that the site publishes for search engines.
Each entry gives a URL and usually a "lastmod" date, nothing else: no title, no summary.
The backfill turns each URL into an entry and triages it from the URL path alone.

Every download goes through the same robots.txt and crawl-delay checks as the feeds.
"""

import calendar
import gzip
import re
import tomllib
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from xpdigest.fetch import USER_AGENT, RobotsDisallowed, _robots_for, _wait_for_crawl_delay
from xpdigest.urls import normalize_url

ROOT = Path(__file__).resolve().parent.parent
HAND_PICKED_FILE = ROOT / "backfill_urls.toml"
HAND_PICKED = "backfill_urls.toml"  # feed_url of hand-picked entries

# About two years back from the day Stage 6 was planned (2026-12-18).
BACKFILL_SINCE = date(2024, 12, 18)


@dataclass
class Found:
    url: str
    published_at: str | None  # ISO date or datetime; best guess until the page is read
    source: str
    feed_url: str             # the sitemap (or list) the URL came from


def parse_sitemap(xml: bytes) -> list[tuple[str, str | None]]:
    """(loc, lastmod) for every <url> or <sitemap> element. Works for both a sitemap and a
    sitemap index, with or without namespaces and CDATA."""
    if xml[:2] == b"\x1f\x8b":
        xml = gzip.decompress(xml)
    root = ET.fromstring(xml)
    out = []
    for el in root:
        tag = el.tag.rsplit("}", 1)[-1]
        if tag not in ("url", "sitemap"):
            continue
        loc = lastmod = None
        for child in el:
            name = child.tag.rsplit("}", 1)[-1]
            if name == "loc":
                loc = (child.text or "").strip()
            elif name == "lastmod":
                lastmod = (child.text or "").strip() or None
        if loc:
            out.append((loc, lastmod))
    return out


def read_sitemap(url: str) -> list[tuple[str, str | None]]:
    """Download one sitemap file (robots.txt and crawl-delay respected) and parse it."""
    rp = _robots_for(url)
    if rp.disallow_all or not rp.can_fetch(USER_AGENT, url):
        raise RobotsDisallowed(f"robots.txt disallows {url}")
    _wait_for_crawl_delay(url, rp)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return parse_sitemap(resp.read())


def _day(value: str | None) -> str:
    return (value or "")[:10]


def slug_date(url: str) -> str | None:
    """Designboom put the publish date at the end of its slugs until January 2026:
    .../kinetic-installation-01-21-2025/ -> 2025-01-21. Impossible dates, and dates in the
    future (one slug ends in "3019"), give None."""
    m = re.search(r"-(\d{1,2})-(\d{1,2})-(\d{4})/?$", url)
    if not m:
        return None
    try:
        day = date(int(m[3]), int(m[1]), int(m[2]))
    except ValueError:
        return None
    return day.isoformat() if day <= datetime.now(timezone.utc).date() else None


def title_from_url(url: str) -> str:
    """A stand-in title until the page is read: the last path segment as words."""
    last = unquote(urlsplit(url).path).rstrip("/").rsplit("/", 1)[-1]
    return last.replace("-", " ").replace("_", " ")


# ---- BizBash: one sitemap file per month, article/archive/<year>/<month>.xml ------------

def bizbash_sitemaps(since: date, until: date) -> list[str]:
    urls, y, m = [], since.year, since.month
    while (y, m) <= (until.year, until.month):
        urls.append(f"https://www.bizbash.com/article/archive/{y}/{calendar.month_name[m].lower()}.xml")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return urls


def bizbash_select(rows, since: date, sitemap: str) -> list[Found]:
    # lastmod matched the page's own publish time in every sampled page (2026-12-18).
    return [Found(normalize_url(loc), lastmod, "BizBash", sitemap)
            for loc, lastmod in rows if _day(lastmod) >= since.isoformat()]


def bizbash(since: date = BACKFILL_SINCE, until: date | None = None) -> list[Found]:
    until = until or datetime.now(timezone.utc).date()
    found = []
    for sm in bizbash_sitemaps(since, until):
        found += bizbash_select(read_sitemap(sm), since, sm)
    return found


# ---- Designboom: Yoast post-sitemapN.xml files, listed in sitemap_index.xml --------------

DESIGNBOOM_INDEX = "https://www.designboom.com/sitemap_index.xml"


def designboom_select(rows, since: date, sitemap: str) -> list[Found]:
    """Date: the slug's date when it has one, else lastmod (which may be a later edit).
    The page's own date replaces it when the article is fetched."""
    out = []
    for loc, lastmod in rows:
        day = slug_date(loc) or _day(lastmod) or None
        if day and day >= since.isoformat():
            out.append(Found(normalize_url(loc), day, "Designboom", sitemap))
    return out


def designboom(since: date = BACKFILL_SINCE) -> list[Found]:
    found = []
    for sm, lastmod in read_sitemap(DESIGNBOOM_INDEX):
        # A file's lastmod is the newest change in it, so older files can be skipped.
        if "/post-sitemap" in sm and _day(lastmod) >= since.isoformat():
            found += designboom_select(read_sitemap(sm), since, sm)
    return found


# ---- Hand-picked pages (backfill_urls.toml) ---------------------------------------------

def hand_picked(stage: str, path: Path = HAND_PICKED_FILE) -> list[Found]:
    items = tomllib.loads(path.read_text(encoding="utf-8")).get("url", [])
    return [Found(normalize_url(i["url"]), i.get("published"), i["source"], HAND_PICKED)
            for i in items if i["stage"] == stage]


STAGES = {"bizbash": bizbash, "designboom": designboom}


def discover(stage: str) -> list[Found]:
    """Every URL for one stage: its sitemaps plus its hand-picked pages, deduped."""
    seen, out = set(), []
    for f in STAGES[stage]() + hand_picked(stage):
        if f.url not in seen:
            seen.add(f.url)
            out.append(f)
    return out
