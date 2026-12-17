"""Fetch RSS/Atom feeds and article pages, respecting robots.txt and crawl-delay."""

import html
import re
import time
import urllib.error
import urllib.request
import urllib.robotparser
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import feedparser
import trafilatura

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


# --- Article pages (Stage 2b) ---------------------------------------------------------

MIN_TEXT_CHARS = 200  # less than this after extraction counts as "no usable text"


class _OgImageParser(HTMLParser):
    """Finds the first <meta property="og:image" content="..."> in a page."""

    def __init__(self):
        super().__init__()
        self.image = None

    def handle_starttag(self, tag, attrs):
        if tag != "meta" or self.image:
            return
        a = dict(attrs)
        if (a.get("property") or a.get("name") or "").lower() == "og:image" and a.get("content"):
            self.image = a["content"].strip()


@dataclass
class ArticleFetch:
    status: str             # ok / robots_disallowed / http_error / no_text
    text: str | None        # extracted main text; kept in memory only, never stored
    image_url: str | None   # og:image, made absolute


def og_image(page_html: str, page_url: str) -> str | None:
    parser = _OgImageParser()
    try:
        parser.feed(page_html)
    except Exception:
        return None
    return urljoin(page_url, parser.image) if parser.image else None


def fetch_article(url: str) -> ArticleFetch:
    """Download one article page (robots.txt and crawl-delay respected) and extract its
    main text and og:image. Never raises for fetch problems: the status says what happened."""
    rp = _robots_for(url)
    if not rp.can_fetch(USER_AGENT, url):
        return ArticleFetch("robots_disallowed", None, None)
    _wait_for_crawl_delay(url, rp)

    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            charset = resp.headers.get_content_charset() or "utf-8"
            page_html = resp.read().decode(charset, errors="replace")
            final_url = resp.geturl()
    except (urllib.error.URLError, TimeoutError, OSError):
        return ArticleFetch("http_error", None, None)

    image = og_image(page_html, final_url)
    text = trafilatura.extract(page_html, url=final_url, include_comments=False,
                               include_tables=True, favor_recall=True)
    if not text or len(text.strip()) < MIN_TEXT_CHARS:
        return ArticleFetch("no_text", None, image)
    return ArticleFetch("ok", text.strip(), image)
