"""Stage 6 backfill: about two years of older articles, from sitemaps and a hand-picked list.

    python -m xpdigest.backfill discover --stage bizbash    # sitemaps -> entries (free)
    python -m xpdigest.backfill triage   --stage bizbash    # Haiku, from the URL alone

Backfill entries are stored with origin = 'backfill' and their stage. The daily run, the
digest and the source-health counts never touch them. Their API spend goes in the
'backfill' pool, which has its own limits, so the daily run's $1 limit is unaffected.
"""

import argparse
import json
import re
import sqlite3
from collections import Counter

import anthropic

from xpdigest import db, sitemaps
from xpdigest.budget import Budget, BudgetExceeded, stopped_message
from xpdigest.prompts import TRIAGE_URL_PROMPT_VERSION, TRIAGE_URL_SYSTEM, triage_url_message
from xpdigest.triage import MODEL as TRIAGE_MODEL
from xpdigest.triage import TriageFailed, make_client, triage_entry

POOL = "backfill"

# BizBash's US and Canada industry-news roundups always go on to the full read: 5 of the
# 18 stored before Stage 6 held yes or maybe projects. Since mid-2025 their URLs read
# "industry-buzz/us-event-industry-news-for-<date>"; before that "us-<three headlines>-and-more",
# filed under industry-buzz or event-production-planning. This matches both (382 URLs, 2026-12-18).
ALWAYS_READ = [
    (re.compile(r"bizbash\.com/(industry-buzz|event-production-planning)/(us|canada)-"),
     "BizBash industry-news roundup: always read in full"),
]


# ---- discover ----------------------------------------------------------------------------

def store_found(conn: sqlite3.Connection, stage: str, found: list[sitemaps.Found]) -> Counter:
    counts = Counter()
    for f in found:
        new = db.insert_entry(conn, {"url": f.url, "title": sitemaps.title_from_url(f.url),
                                     "summary": None, "published_at": f.published_at,
                                     "source": f.source, "feed_url": f.feed_url,
                                     "origin": "backfill", "backfill_stage": stage})
        counts["new" if new else "already stored"] += 1
    conn.commit()
    return counts


def discover(conn: sqlite3.Connection, stage: str) -> None:
    found = sitemaps.discover(stage)
    counts = store_found(conn, stage, found)
    by_source = Counter(f.source for f in found)
    print(f"{stage}: {len(found)} URLs found ({', '.join(f'{s} {n}' for s, n in by_source.items())}); "
          f"{counts['new']} new, {counts['already stored']} already stored")


# ---- triage ------------------------------------------------------------------------------

def entries_needing_triage(conn: sqlite3.Connection, stage: str,
                           limit: int | None = None) -> list[sqlite3.Row]:
    sql = f"""SELECT e.* FROM entries e LEFT JOIN triage t ON t.entry_id = e.id
              WHERE t.entry_id IS NULL AND e.origin = 'backfill' AND e.backfill_stage = ?
              AND {db._not_given_up('triage')} ORDER BY e.id"""
    params: list = [stage]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def rule_for(entry) -> str | None:
    """Reason text if the entry skips the model and is always read, else None."""
    if entry["feed_url"] == sitemaps.HAND_PICKED:
        return "hand-picked in backfill_urls.toml"
    for pattern, reason in ALWAYS_READ:
        if pattern.search(entry["url"]):
            return reason
    return None


def triage(conn: sqlite3.Connection, stage: str, client, budget: Budget,
           limit: int | None = None) -> Counter:
    counts = Counter()
    for entry in entries_needing_triage(conn, stage, limit):
        rule = rule_for(entry)
        if rule:
            db.insert_triage(conn, entry["id"], {"verdict": "maybe", "reason": rule},
                             "rule", 0, basis="rule")
            conn.commit()
            counts["rule"] += 1
            continue
        try:
            result = triage_entry(client, entry, budget=budget, system=TRIAGE_URL_SYSTEM,
                                  user_message=triage_url_message(entry))
        except BudgetExceeded as exc:
            print(stopped_message("backfill triage", exc))
            counts["stopped"] = 1
            break
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            raise SystemExit(f"API key rejected: {exc.message}")
        except (anthropic.APIError, TriageFailed, json.JSONDecodeError) as exc:
            db.record_failure(conn, entry["id"], "triage", str(exc))
            conn.commit()
            counts["failed"] += 1
            continue
        db.insert_triage(conn, entry["id"], result, TRIAGE_MODEL, TRIAGE_URL_PROMPT_VERSION,
                         basis="url")
        db.clear_failure(conn, entry["id"], "triage")
        conn.commit()
        counts[result["verdict"]] += 1
    return counts


# ---- command line ------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 6 backfill.")
    parser.add_argument("command", choices=["discover", "triage"])
    parser.add_argument("--stage", required=True, choices=sorted(sitemaps.STAGES))
    parser.add_argument("--limit", type=int, help="at most this many entries")
    parser.add_argument("--db", default=str(db.DEFAULT_DB), help="database file")
    args = parser.parse_args()

    conn = db.connect(args.db)
    if args.command == "discover":
        discover(conn, args.stage)
    elif args.command == "triage":
        budget = Budget(conn, "backfill-triage", pool=POOL, stage=args.stage)
        counts = triage(conn, args.stage, make_client(), budget, args.limit)
        print(f"{args.stage} triage: yes {counts['yes']}, maybe {counts['maybe']}, "
              f"no {counts['no']}, always read (rule) {counts['rule']}, failed {counts['failed']}")
        print(budget.summary())
    conn.close()


if __name__ == "__main__":
    main()
