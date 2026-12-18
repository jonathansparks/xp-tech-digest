"""Network probe (Stage 5): python -m xpdigest.probe [--out PATH] [--per-source N]

Checks whether this machine can reach each enabled source: robots.txt, the feed, and
the newest N article pages stored for that source. It uses the same fetch helpers as the
pipeline, so robots.txt and crawl-delay are respected. Makes no API calls and writes
nothing to the database. Article text is extracted in memory and only its length is
printed; it is never shown or saved.

Run it on your own machine and in GitHub Actions and compare the two tables: a source that
works locally but not on GitHub is being blocked by the site, not broken.

--backfill (Stage 6 planning) checks the backfill sources instead: robots.txt, one sitemap
file (how many URLs it lists) and one sample page per source.
"""

import argparse
import gzip
import os
import re
import urllib.request
from pathlib import Path

from xpdigest import db
from xpdigest.fetch import (USER_AGENT, _robots_for, _wait_for_crawl_delay, fetch_article,
                            fetch_feed)
from xpdigest.health import enabled_feeds
import tomllib

FEEDS_FILE = Path(__file__).resolve().parent.parent / "feeds.toml"


def probe(per_source: int = 2) -> str:
    feeds = {f["name"]: f["url"] for f in
             tomllib.loads(FEEDS_FILE.read_text(encoding="utf-8"))["feed"]}
    conn = db.connect()
    lines = ["| Source | robots.txt | Feed | Article | Fetch | Text chars | og:image |",
             "|---|---|---|---|---|---|---|"]
    for name in enabled_feeds():
        url = feeds[name]
        rp = _robots_for(url)
        robots = ("disallow all (401/403)" if rp.disallow_all
                  else "allowed" if rp.can_fetch(USER_AGENT, url) else "feed disallowed")
        try:
            feed = f"ok, {len(fetch_feed(name, url))} items"
        except Exception as exc:
            feed = f"FAILED: {exc}"[:80]
        rows = conn.execute("SELECT id, url FROM entries WHERE source = ? ORDER BY id DESC LIMIT ?",
                            (name, per_source)).fetchall()
        if not rows:
            lines.append(f"| {name} | {robots} | {feed} | - | - | - | - |")
        for r in rows:
            result = fetch_article(r["url"])
            chars = len(result.text) if result.text else 0
            result.text = None  # length only; the text itself is dropped here
            lines.append(f"| {name} | {robots} | {feed} | #{r['id']} | {result.status} | "
                         f"{chars} | {'yes' if result.image_url else 'no'} |")
    conn.close()
    return "\n".join(lines) + "\n"


# (source, sitemap file or None, sample page). Chosen 2026-12-18 while planning Stage 6.
BACKFILL_CHECKS = [
    ("BizBash", "https://www.bizbash.com/article/archive/2025/june.xml",
     "https://www.bizbash.com/event-production-planning/winners-of-bizbash-s-13th-annual-event-experience-awards"),
    ("Designboom", "https://www.designboom.com/post-sitemap70.xml",
     "https://www.designboom.com/art/eight-suspended-red-ovoids-spy-pendular-sequences-kinetic-installation-balloon-museum-01-21-2025/"),
    ("Creative Review", "https://www.creativereview.co.uk/article_sitemap?y=2025&m=06",
     "https://www.creativereview.co.uk/article/a-look-at-this-year-s-d-ad-yellow-pencil-winners/4t0zw0p7cpyyst79yds5rdyv5c"),
    ("The Drum", "https://www.thedrum.com/sitemap/articles/articles-2025-01.xml.gz",
     "https://www.thedrum.com/news/cannes-lions-2025-view-all-the-grand-prix-winning-ads"),
    ("Cannes Lions", None, "https://www.canneslions.com/awards/lions/experiential"),
    ("Love the Work (Cannes)", "https://www.lovethework.com/sitemap/entries.xml",
     "https://www.lovethework.com/awards/winners-shortlists"),
    ("Clios", None, "https://clios.com/awards/winners-gallery/details/"),
    ("D&AD", "https://www.dandad.org/sitemaps/professional-entries.xml",
     "https://www.dandad.org/work/d-ad-awards-archive/stella-artois-claustrobars"),
    ("Ex Awards (Event Marketer)", "https://www.eventmarketer.com/awards-sitemap.xml",
     "https://www.eventmarketer.com/event/ex-awards-2025/"),
]


def _sitemap_count(url: str) -> str:
    rp = _robots_for(url)
    if rp.disallow_all or not rp.can_fetch(USER_AGENT, url):
        return "robots disallows"
    _wait_for_crawl_delay(url, rp)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            status, body = resp.status, resp.read()
    except Exception as exc:
        return f"FAILED: {exc}"[:60]
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    n = len(re.findall(rb"<loc>", body))
    return f"HTTP {status}, {n} URLs" if n else f"HTTP {status}, no URLs ({len(body)} bytes)"


def probe_backfill() -> str:
    lines = ["| Source | robots.txt | Sitemap file | Sample page | Text chars | og:image |",
             "|---|---|---|---|---|---|"]
    for name, sitemap, page in BACKFILL_CHECKS:
        rp = _robots_for(page)
        robots = ("disallow all (401/403 or bot check)" if rp.disallow_all
                  else "allowed" if rp.can_fetch(USER_AGENT, page) else "page disallowed")
        sm = _sitemap_count(sitemap) if sitemap else "-"
        result = fetch_article(page)
        chars = len(result.text) if result.text else 0
        result.text = None  # length only
        lines.append(f"| {name} | {robots} | {sm} | {result.status} | {chars} | "
                     f"{'yes' if result.image_url else 'no'} |")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Check which sources this machine can reach.")
    parser.add_argument("--out", help="also write the table to this file")
    parser.add_argument("--per-source", type=int, default=2, help="article pages per source")
    parser.add_argument("--backfill", action="store_true",
                        help="check the Stage 6 backfill sources instead of the feeds")
    args = parser.parse_args()
    table = probe_backfill() if args.backfill else probe(args.per_source)
    print(table)
    if args.out:
        Path(args.out).write_text(table, encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(("## Backfill probe" if args.backfill else "## Network probe") + "\n\n" + table)


if __name__ == "__main__":
    main()
