"""Network probe (Stage 5): python -m xpdigest.probe [--out PATH] [--per-source N]

Checks whether this machine can reach each enabled source: robots.txt, the feed, and
the newest N article pages stored for that source. It uses the same fetch helpers as the
pipeline, so robots.txt and crawl-delay are respected. Makes no API calls and writes
nothing to the database. Article text is extracted in memory and only its length is
printed; it is never shown or saved.

Run it on your own machine and in GitHub Actions and compare the two tables: a source that
works locally but not on GitHub is being blocked by the site, not broken.
"""

import argparse
import os
from pathlib import Path

from xpdigest import db
from xpdigest.fetch import USER_AGENT, _robots_for, fetch_article, fetch_feed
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Check which sources this machine can reach.")
    parser.add_argument("--out", help="also write the table to this file")
    parser.add_argument("--per-source", type=int, default=2, help="article pages per source")
    args = parser.parse_args()
    table = probe(args.per_source)
    print(table)
    if args.out:
        Path(args.out).write_text(table, encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("## Network probe\n\n" + table)


if __name__ == "__main__":
    main()
