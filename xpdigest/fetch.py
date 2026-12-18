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

USER_AGENT = "xp-tech-digest/0.1 (+https://github.com/jonathansparks/xp-tech-digest)"
SUMMARY_MAX = 500

_robots_cache: dict[str, urllib.robotparser.RobotFileParser] = {}
_last_hit: dict[str, float] = {}

# Seconds to wait between requests to the same host even when robots.txt sets no
# crawl-delay. 0 for the daily run (a few pages a day); the backfill sets it to 2 (Stage 6).
MIN_HOST_DELAY = 0.0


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
                body = resp.read().decode("utf-8", errors="replace")
                if "html" in (resp.headers.get_content_type() or "") or body.lstrip()[:1] == "<":
                    # A bot-check page (e.g. Cloudflare) served instead of robots.txt has no
                    # rules, so it would read as "allow all". Treat it as disallow instead.
                    rp.disallow_all = True
                else:
                    rp.parse(body.splitlines())
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                rp.disallow_all = True  # same rule RobotFileParser.read() applies
            else:
                rp.allow_all = True  # no robots.txt (e.g. 404) means no restrictions
        _robots_cache[base] = rp
    return _robots_cache[base]


def _wait_for_crawl_delay(url: str, rp: urllib.robotparser.RobotFileParser) -> None:
    host = urlsplit(url).netloc
    delay = max(rp.crawl_delay(USER_AGENT) or 0, MIN_HOST_DELAY)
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
ARTICLE_TIMEOUT = 60  # seconds per attempt; some sites (VMSD) are slow
ARTICLE_RETRIES = 1   # one more try after a timeout, dropped connection or 5xx
RETRY_PAUSE = 5       # seconds to wait before retrying


_META_NAMES = ("og:image", "og:title", "og:description", "description",
               "twitter:title", "twitter:description", "article:published_time",
               "parsely-pub-date", "datepublished")


class _MetaParser(HTMLParser):
    """Collects the first value of each <meta> tag in _META_NAMES, plus the <title>.
    A real HTML parser, so quotes and apostrophes inside content="..." are handled."""

    def __init__(self):
        super().__init__()
        self.meta: dict[str, str] = {}
        self._in_title = False
        self.title = ""

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        if tag != "meta":
            return
        a = dict(attrs)
        key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
        if key in _META_NAMES and a.get("content") and key not in self.meta:
            self.meta[key] = a["content"].strip()

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


@dataclass
class PageMeta:
    """What a page says about itself. Used by the backfill (Stage 6) in place of a feed's
    title, summary and date. Short fields only: never the article text."""
    title: str | None = None
    description: str | None = None
    published_at: str | None = None


@dataclass
class ArticleFetch:
    status: str             # ok / robots_disallowed / http_error / no_text
    text: str | None        # extracted main text; kept in memory only, never stored
    image_url: str | None   # og:image, made absolute
    meta: PageMeta | None = None  # filled whenever the page was downloaded


def _parse_meta(page_html: str) -> _MetaParser:
    parser = _MetaParser()
    try:
        parser.feed(page_html)
    except Exception:
        pass
    return parser


def og_image(page_html: str, page_url: str) -> str | None:
    image = _parse_meta(page_html).meta.get("og:image")
    return urljoin(page_url, image) if image else None


def page_meta(page_html: str) -> PageMeta:
    p = _parse_meta(page_html)
    m = p.meta
    title = m.get("og:title") or m.get("twitter:title") or p.title.strip() or None
    description = m.get("og:description") or m.get("description") or m.get("twitter:description")
    published = m.get("article:published_time") or m.get("parsely-pub-date") or m.get("datepublished")
    if not published:
        found = re.search(r'"datePublished"\s*:\s*"([^"]+)"', page_html)
        published = found.group(1) if found else None
    return PageMeta(title=html.unescape(title) if title else None,
                    description=_clean_summary(description) if description else None,
                    published_at=published)


def _is_retryable(exc: Exception) -> bool:
    """Timeouts, dropped connections and server errors may pass on a second try.
    4xx answers (403 bot blocks, 404) will not, so they aren't retried."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    return True


def _download_with_retry(url: str, rp) -> tuple[str, str] | None:
    """Returns (html, final url), or None after a failure that a retry didn't fix."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1 + ARTICLE_RETRIES):
        if attempt:
            time.sleep(RETRY_PAUSE)
            _wait_for_crawl_delay(url, rp)
        try:
            with urllib.request.urlopen(req, timeout=ARTICLE_TIMEOUT) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.read().decode(charset, errors="replace"), resp.geturl()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if not _is_retryable(exc):
                return None
    return None


def fetch_article(url: str) -> ArticleFetch:
    """Download one article page (robots.txt and crawl-delay respected) and extract its
    main text and og:image. Never raises for fetch problems: the status says what happened."""
    rp = _robots_for(url)
    if not rp.can_fetch(USER_AGENT, url):
        return ArticleFetch("robots_disallowed", None, None)
    _wait_for_crawl_delay(url, rp)

    page = _download_with_retry(url, rp)
    if page is None:
        return ArticleFetch("http_error", None, None)
    page_html, final_url = page

    image = og_image(page_html, final_url)
    meta = page_meta(page_html)
    text = trafilatura.extract(page_html, url=final_url, include_comments=False,
                               include_tables=True, favor_recall=True)
    if not text or len(text.strip()) < MIN_TEXT_CHARS:
        return ArticleFetch("no_text", None, image, meta)
    return ArticleFetch("ok", text.strip(), image, meta)
