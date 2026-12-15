"""Fetch and parse one RSS/Atom feed, respecting robots.txt."""

import html
import re
import time
import urllib.error
import urllib.request
import urllib.robotparser
from datetime import datetime, timezone
from urllib.parse import urlsplit

import feedparser

from xpdigest.urls import normalize_url

USER_AGENT = "xp-tech-digest/0.1"
SUMMARY_MAX = 500

_robots_cache: dict[str, urllib.robotparser.RobotFileParser] = {}
_last_hit: dict[str, float] = {}


class RobotsDisallowed(Exception):
    pass


def _robots_for(url: str) -> urllib.robotparser.RobotFileParser:
    parts = urlsplit(url)
    base = f"{parts.scheme}://{parts.netloc}"
    if base not in _robots_cache:
        # Fetch robots.txt ourselves so it goes out with our User-Agent;
        # RobotFileParser.read() uses Python's default agent, which some sites block.
        rp = urllib.robotparser.RobotFileParser(base + "/robots.txt")
        req = urllib.request.Request(base + "/robots.txt", headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                rp.parse(resp.read().decode("utf-8", errors="replace").splitlines())
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                rp.disallow_all = True  # same rule RobotFileParser.read() applies
            else:
                rp.allow_all = True  # no robots.txt (e.g. 404) means no restrictions
        _robots_cache[base] = rp
    return _robots_cache[base]


def _wait_for_crawl_delay(url: str, rp: urllib.robotparser.RobotFileParser) -> None:
    host = urlsplit(url).netloc
    delay = rp.crawl_delay(USER_AGENT) or 0
    elapsed = time.monotonic() - _last_hit.get(host, float("-inf"))
    if elapsed < delay:
        time.sleep(delay - elapsed)
    _last_hit[host] = time.monotonic()


def _clean_summary(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = re.sub(r"\s+", " ", html.unescape(text)).strip()
    if len(text) > SUMMARY_MAX:
        text = text[: SUMMARY_MAX - 1].rsplit(" ", 1)[0] + "…"
    return text


def _published(item) -> str | None:
    struct = item.get("published_parsed") or item.get("updated_parsed")
    if not struct:
        return None
    return datetime(*struct[:6], tzinfo=timezone.utc).isoformat()


def fetch_feed(name: str, feed_url: str) -> list[dict]:
    rp = _robots_for(feed_url)
    if not rp.can_fetch(USER_AGENT, feed_url):
        raise RobotsDisallowed(f"robots.txt disallows {feed_url}")
    _wait_for_crawl_delay(feed_url, rp)

    parsed = feedparser.parse(feed_url, agent=USER_AGENT)
    status = parsed.get("status")
    if status and status >= 400:
        raise RuntimeError(f"HTTP {status} from {feed_url}")
    if parsed.bozo and not parsed.entries:
        raise RuntimeError(f"Could not parse feed: {parsed.bozo_exception}")

    entries = []
    for item in parsed.entries:
        link = item.get("link")
        if not link:
            continue
        entries.append(
            {
                "url": normalize_url(link),
                "title": (item.get("title") or "").strip(),
                "summary": _clean_summary(item.get("summary", "")),
                "published_at": _published(item),
                "source": name,
                "feed_url": feed_url,
            }
        )
    return entries
