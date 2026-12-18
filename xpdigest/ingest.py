"""Entry point: python -m xpdigest.ingest

Each feed's result (ok or failed, items seen, items new) is saved in feed_checks so the
health check can spot a source that has stopped working. One bad feed doesn't stop the
run; if every feed fails, the command exits with an error, since that points at the
network or the machine rather than at the sources.
"""

import tomllib
from pathlib import Path

from xpdigest import db
from xpdigest.fetch import fetch_feed

FEEDS_FILE = Path(__file__).resolve().parent.parent / "feeds.toml"


def main() -> None:
    feeds = tomllib.loads(FEEDS_FILE.read_text(encoding="utf-8"))["feed"]
    conn = db.connect()
    tried = failed = 0
    for feed in feeds:
        name = feed["name"]
        if not feed.get("enabled", True) or not feed.get("url"):
            print(f"{name}: skipped (disabled)")
            continue
        tried += 1
        try:
            entries = fetch_feed(name, feed["url"])
        except Exception as exc:  # one bad feed shouldn't stop the run
            failed += 1
            db.record_feed_check(conn, name, error=f"{type(exc).__name__}: {exc}")
            conn.commit()
            print(f"{name}: FAILED - {exc}")
            continue
        new = sum(db.insert_entry(conn, e) for e in entries)
        db.record_feed_check(conn, name, seen=len(entries), new=new)
        conn.commit()
        print(f"{name}: {len(entries)} seen, {new} new")
    conn.close()
    if tried and failed == tried:
        raise SystemExit(f"Every feed failed ({failed} of {tried}).")


if __name__ == "__main__":
    main()
