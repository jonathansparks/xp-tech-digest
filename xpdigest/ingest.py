"""Entry point: python -m xpdigest.ingest"""

import tomllib
from pathlib import Path

from xpdigest import db
from xpdigest.fetch import fetch_feed

FEEDS_FILE = Path(__file__).resolve().parent.parent / "feeds.toml"


def main() -> None:
    feeds = tomllib.loads(FEEDS_FILE.read_text(encoding="utf-8"))["feed"]
    conn = db.connect()
    for feed in feeds:
        name = feed["name"]
        if not feed.get("enabled", True) or not feed.get("url"):
            print(f"{name}: skipped (disabled)")
            continue
        try:
            entries = fetch_feed(name, feed["url"])
        except Exception as exc:  # one bad feed shouldn't stop the run
            print(f"{name}: FAILED - {exc}")
            continue
        new = sum(db.insert_entry(conn, e) for e in entries)
        conn.commit()
        print(f"{name}: {len(entries)} seen, {new} new")
    conn.close()


if __name__ == "__main__":
    main()
