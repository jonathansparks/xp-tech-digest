"""Source health check (Stage 5): python -m xpdigest.health [--flags-out PATH]

Reads the database only. Prints a short markdown report: spend, entries per source, and
flags for anything that needs a look:
  - a feed that failed on its last FEED_FAIL_RUNS checks in a row
  - an enabled feed with no new entries in QUIET_DAYS days
  - a source whose last FETCH_FAIL_RUNS article fetches all failed after earlier ones
    worked (a new block, as happened to VMSD)
  - entries set aside after repeated API failures

In GitHub Actions the report is also added to the run's summary page. --flags-out writes
just the flags (an empty file when there are none); the workflow uses it to open or
update the "Source health" issue.
"""

import argparse
import os
import sqlite3
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from xpdigest import db

FEEDS_FILE = Path(__file__).resolve().parent.parent / "feeds.toml"
FEED_FAIL_RUNS = 3
QUIET_DAYS = 14
FETCH_FAIL_RUNS = 3


def _ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def enabled_feeds(path: Path = FEEDS_FILE) -> list[str]:
    feeds = tomllib.loads(path.read_text(encoding="utf-8"))["feed"]
    return [f["name"] for f in feeds if f.get("enabled", True) and f.get("url")]


def find_flags(conn: sqlite3.Connection, feeds: list[str], now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    flags = []

    for source in feeds:
        checks = conn.execute(
            "SELECT status, error FROM feed_checks WHERE source = ? ORDER BY id DESC LIMIT ?",
            (source, FEED_FAIL_RUNS)).fetchall()
        if len(checks) == FEED_FAIL_RUNS and all(c["status"] == "failed" for c in checks):
            flags.append(f"**{source}**: feed failed on the last {FEED_FAIL_RUNS} runs "
                         f"(latest: {checks[0]['error']})")

        seen = [_ts(r[0]) for r in conn.execute(
            "SELECT first_seen_at FROM entries WHERE source = ? AND origin = 'feed'", (source,))]
        first_check = conn.execute("SELECT MIN(checked_at) FROM feed_checks WHERE source = ?",
                                   (source,)).fetchone()[0]
        # Only judge quietness once the feed has been checked for QUIET_DAYS.
        if first_check and _ts(first_check) <= now - timedelta(days=QUIET_DAYS):
            if not seen or max(seen) < now - timedelta(days=QUIET_DAYS):
                last = max(seen).date().isoformat() if seen else "never"
                flags.append(f"**{source}**: no new entries in {QUIET_DAYS} days "
                             f"(last new entry: {last})")

        fetches = conn.execute(
            """SELECT a.fetch_status FROM articles a JOIN entries e ON e.id = a.entry_id
               WHERE e.source = ? AND e.origin = 'feed'
               ORDER BY a.classified_at DESC, a.entry_id DESC""",
            (source,)).fetchall()
        recent, earlier = fetches[:FETCH_FAIL_RUNS], fetches[FETCH_FAIL_RUNS:]
        if (len(recent) == FETCH_FAIL_RUNS and all(r[0] != "ok" for r in recent)
                and any(r[0] == "ok" for r in earlier)):
            flags.append(f"**{source}**: the last {FETCH_FAIL_RUNS} article fetches failed "
                         f"({', '.join(r[0] for r in recent)}) after earlier ones worked; "
                         "its entries are becoming summary-only leads")

    for r in conn.execute(
            """SELECT f.entry_id, f.step, f.count, f.last_error, e.source, e.title
               FROM failures f JOIN entries e ON e.id = f.entry_id
               WHERE f.count >= ? ORDER BY f.entry_id""", (db.MAX_FAILURES,)):
        flags.append(f"**{r['source']}** #{r['entry_id']} \"{r['title']}\": {r['step']} failed "
                     f"{r['count']} times and is set aside (latest: {r['last_error']})")
    return flags


def report(conn: sqlite3.Connection, feeds: list[str], flags: list[str],
           now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    today = now.date().isoformat()
    week_ago = (now - timedelta(days=7)).isoformat()
    spent_today = conn.execute("SELECT COALESCE(SUM(cost), 0) FROM api_spend "
                               "WHERE substr(at, 1, 10) = ? AND pool = 'daily'", (today,)).fetchone()[0]
    spent_week = conn.execute("SELECT COALESCE(SUM(cost), 0) FROM api_spend "
                              "WHERE at >= ? AND pool = 'daily'", (week_ago,)).fetchone()[0]
    backfill_week = conn.execute("SELECT COALESCE(SUM(cost), 0) FROM api_spend "
                                 "WHERE at >= ? AND pool = 'backfill'", (week_ago,)).fetchone()[0]
    lines = ["## Source health", ""]
    if flags:
        lines += ["### Needs a look", ""] + [f"- {f}" for f in flags] + [""]
    else:
        lines += ["No flags.", ""]
    lines += [f"API spend (daily run): ${spent_today:.2f} today (UTC), ${spent_week:.2f} in the "
              f"last 7 days. Backfill: ${backfill_week:.2f} in the last 7 days.",
              "", "| Source | Last feed check | New entries, last 7 days |", "|---|---|---|"]
    for source in feeds:
        last = conn.execute("SELECT status, seen, new FROM feed_checks WHERE source = ? "
                            "ORDER BY id DESC LIMIT 1", (source,)).fetchone()
        new_week = sum(1 for r in conn.execute(
            "SELECT first_seen_at FROM entries WHERE source = ? AND origin = 'feed'", (source,))
            if _ts(r[0]) >= now - timedelta(days=7))
        state = "-" if last is None else (
            "failed" if last["status"] == "failed" else f"ok ({last['seen']} seen, {last['new']} new)")
        lines.append(f"| {source} | {state} | {new_week} |")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Check sources and spend; print a report.")
    parser.add_argument("--flags-out", help="write only the flags to this file")
    args = parser.parse_args()

    conn = db.connect()
    feeds = enabled_feeds()
    flags = find_flags(conn, feeds)
    text = report(conn, feeds, flags)
    conn.close()
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text)
    if args.flags_out:
        Path(args.flags_out).write_text("".join(f"- {f}\n" for f in flags), encoding="utf-8")


if __name__ == "__main__":
    main()
