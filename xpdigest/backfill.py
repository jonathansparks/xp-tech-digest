"""Stage 6 backfill: about two years of older articles, from sitemaps and a hand-picked list.

    python -m xpdigest.backfill run      --stage bizbash   # what the workflow runs: all below
    python -m xpdigest.backfill discover --stage bizbash   # sitemaps -> entries (free)
    python -m xpdigest.backfill triage   --stage bizbash   # Haiku, from the URL alone
    python -m xpdigest.backfill collect  --stage bizbash   # store finished batch results
    python -m xpdigest.backfill submit   --stage bizbash   # fetch pages, send one batch
    python -m xpdigest.backfill status   --stage bizbash [--check-complete]

Backfill entries are stored with origin = 'backfill' and their stage. The daily run, the
digest and the source-health counts never touch them. Their API spend goes in the
'backfill' pool, which has its own daily limit and a lifetime cap per stage.

Classification uses the Message Batches API (half price, results within 24 hours):
- submit fetches pages (robots.txt and crawl-delay respected, at least 2 s per host),
  keeps the article text in memory only, and sends it as one batch. The database records
  only which entries went into which batch. If sending fails, nothing is recorded and the
  pages are fetched again next run.
- collect, in a later run, stores each finished result. Items that were refused or cut
  off are retried one at a time with the normal synchronous call (server-side fallback,
  larger max_tokens), which fetches the page again. Each collected batch is then deleted
  on Anthropic's side so the article text isn't kept there for the usual 29 days.
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import anthropic

from xpdigest import classify, db, fetch, sitemaps
from xpdigest.budget import (Budget, BudgetExceeded, estimate_tokens, stopped_message,
                             worst_case)
from xpdigest.classify import (MODEL as CLASSIFY_MODEL, ClassifyFailed, CutOff, Refused,
                               classify_entry, parse_answer, request_params)
from xpdigest.fetch import fetch_article
from xpdigest.prompts import (CLASSIFY_PROMPT_VERSION, CLASSIFY_SYSTEM, TRIAGE_URL_PROMPT_VERSION,
                              TRIAGE_URL_SYSTEM, classify_user_message, triage_url_message)
from xpdigest.triage import MODEL as TRIAGE_MODEL
from xpdigest.triage import TriageFailed, make_client, triage_entry

POOL = "backfill"
HOST_DELAY = 2.0          # seconds between requests to one site, when robots.txt sets none
CUSTOM_ID_PREFIX = "bf-e"  # batch request ids are "bf-e<entry id>"
NOT_OURS = "(not ours)"    # stage recorded for batches in the workspace that aren't ours

# max_tokens per batch item: the article's length in characters / 6, between these bounds.
# The largest answer so far was about 5,400 tokens (entry 78, a 19-project roundup); a
# 53,000-character awards roundup used 4,100. A smaller max_tokens keeps the worst-case
# reservation small. An answer cut off at its limit is retried synchronously at 16k.
BATCH_MIN_TOKENS, BATCH_MAX_TOKENS = classify.MIN_TOKENS, classify.MAX_TOKENS

# BizBash's US and Canada industry-news roundups always go on to the full read: 5 of the
# 18 stored before Stage 6 held yes or maybe projects. Since mid-2025 their URLs read
# "industry-buzz/us-event-industry-news-for-<date>"; before that "us-<three headlines>-and-more",
# filed under industry-buzz or event-production-planning. This matches both (382 URLs, 2026-12-18).
ALWAYS_READ = [
    (re.compile(r"bizbash\.com/(industry-buzz|event-production-planning)/(us|canada)-"),
     "BizBash industry-news roundup: always read in full"),
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _out_of_time(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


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
              AND {db._not_given_up('triage')}
              ORDER BY e.feed_url = ? DESC, e.id"""  # hand-picked pages first
    params: list = [stage, sitemaps.HAND_PICKED]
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
           limit: int | None = None, deadline: float | None = None) -> Counter:
    counts = Counter()
    for entry in entries_needing_triage(conn, stage, limit):
        if _out_of_time(deadline):
            counts["out of time"] = 1
            break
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


# ---- shared by submit, collect and the synchronous retry ---------------------------------

def _apply_page_meta(conn: sqlite3.Connection, entry, fetched) -> dict:
    """Replace the URL-derived title and the sitemap date with what the page says, and
    store its meta description as the summary. Returns the updated entry as a dict."""
    e = dict(entry)
    m = fetched.meta
    if m is not None:
        e["title"] = m.title or e["title"]
        e["summary"] = m.description or e["summary"]
        e["published_at"] = m.published_at or e["published_at"]
        conn.execute("UPDATE entries SET title = ?, summary = ?, published_at = ? WHERE id = ?",
                     (e["title"], e["summary"], e["published_at"], e["id"]))
    return e


def _store_fetch_failure(conn: sqlite3.Connection, entry_id: int, fetched) -> None:
    """The page couldn't be read: record why and classify nothing (decided 2026-12-18:
    no classifying backfill entries from a URL alone)."""
    db.insert_classification(conn, entry_id, basis="feed_summary", fetch_status=fetched.status,
                             image_url=fetched.image_url, model="none (fetch failed)",
                             prompt_version=CLASSIFY_PROMPT_VERSION, projects=[])


def _set_item(conn: sqlite3.Connection, entry_id: int, status: str) -> None:
    conn.execute("UPDATE batch_items SET status = ? WHERE entry_id = ?", (status, entry_id))


def _fail(conn: sqlite3.Connection, entry_id: int, error: str, *, at_once: bool = False) -> str:
    """Count a failure; the item goes back in the queue, or is set aside after
    MAX_FAILURES (or at once, for errors a retry can't fix). Returns the new status."""
    count = db.record_failure(conn, entry_id, "classify", error)
    if at_once and count < db.MAX_FAILURES:
        conn.execute("UPDATE failures SET count = ? WHERE entry_id = ? AND step = 'classify'",
                     (db.MAX_FAILURES, entry_id))
        count = db.MAX_FAILURES
    status = "set_aside" if count >= db.MAX_FAILURES else "requeue"
    _set_item(conn, entry_id, status)
    return status


# ---- reset after a prompt change ---------------------------------------------------------

def reset_old_results(conn: sqlite3.Connection, stage: str) -> int:
    """Delete the results of entries classified with an older classify prompt, so the next
    run fetches and classifies them again. Triage verdicts and recorded spend are kept.
    Entries waiting in an open batch are left alone. Returns how many entries were reset."""
    ids = [r[0] for r in conn.execute(
        """SELECT a.entry_id FROM articles a JOIN entries e ON e.id = a.entry_id
           WHERE e.origin = 'backfill' AND e.backfill_stage = ? AND a.prompt_version < ?
             AND a.entry_id NOT IN (SELECT entry_id FROM batch_items WHERE status = 'submitted')""",
        (stage, CLASSIFY_PROMPT_VERSION))]
    with conn:
        for eid in ids:
            conn.execute("DELETE FROM projects WHERE entry_id = ?", (eid,))
            conn.execute("DELETE FROM articles WHERE entry_id = ?", (eid,))
            conn.execute("DELETE FROM batch_items WHERE entry_id = ?", (eid,))
    return len(ids)


# ---- submit ------------------------------------------------------------------------------

def entries_to_submit(conn: sqlite3.Connection, stage: str) -> list[sqlite3.Row]:
    """Passed triage, not read yet, not waiting in a batch, not set aside."""
    return conn.execute(
        f"""SELECT e.* FROM entries e
            JOIN triage t ON t.entry_id = e.id
            LEFT JOIN articles a ON a.entry_id = e.id
            LEFT JOIN batch_items b ON b.entry_id = e.id
            WHERE e.origin = 'backfill' AND e.backfill_stage = ?
              AND t.verdict IN ('yes', 'maybe') AND a.entry_id IS NULL
              AND (b.entry_id IS NULL OR b.status = 'requeue')
              AND {db._not_given_up('classify')}
            ORDER BY e.feed_url = ? DESC, e.id""", (stage, sitemaps.HAND_PICKED)).fetchall()


def batch_max_tokens(article_text: str) -> int:
    return classify.answer_max_tokens(article_text)  # the same rule as synchronous classify


def unknown_batches_running(conn: sqlite3.Connection, client) -> list[str]:
    """Batches in the workspace still processing that we have no record of. One may be ours
    from a run that crashed after sending it; sending more now could pay twice for the same
    entries, so submit waits until it has ended and collect has adopted it."""
    known = {r[0] for r in conn.execute("SELECT id FROM batches")}
    running = []
    for i, b in enumerate(client.messages.batches.list(limit=50)):
        if i >= 50:
            break
        if b.id not in known and b.processing_status != "ended":
            running.append(b.id)
    return running


def submit(conn: sqlite3.Connection, stage: str, client, budget: Budget,
           limit: int | None = None, deadline: float | None = None) -> Counter:
    """Fetch up to `limit` pages and send the readable ones as one batch."""
    counts = Counter()
    waiting = unknown_batches_running(conn, client)
    if waiting:
        print(f"Not sending a batch: unknown batch still processing ({', '.join(waiting)}).")
        counts["waiting"] = 1
        return counts

    requests, items, reserved = [], [], 0.0
    for entry in entries_to_submit(conn, stage):
        if (limit is not None and counts["fetched"] >= limit) or _out_of_time(deadline):
            break
        fetched = fetch_article(entry["url"])
        counts["fetched"] += 1
        e = _apply_page_meta(conn, entry, fetched)
        if fetched.status != "ok":
            _store_fetch_failure(conn, entry["id"], fetched)
            conn.execute("DELETE FROM batch_items WHERE entry_id = ?", (entry["id"],))
            conn.commit()
            counts[f"fetch {fetched.status}"] += 1
            continue
        conn.commit()  # the page's title, summary and date; never its text

        user_message = classify_user_message(e, fetched.text)
        max_tokens = batch_max_tokens(fetched.text)
        fetched.text = None
        worst = worst_case(estimate_tokens(CLASSIFY_SYSTEM, user_message), max_tokens,
                           CLASSIFY_MODEL, fallback=False, batch=True)
        try:
            budget.check(reserved + worst)
        except BudgetExceeded as exc:
            print(stopped_message("backfill submit", exc))
            counts["stopped at limit"] = 1
            break
        requests.append({"custom_id": f"{CUSTOM_ID_PREFIX}{entry['id']}",
                         "params": request_params(user_message, max_tokens)})
        items.append((entry["id"], max_tokens, fetched.image_url))
        reserved += worst

    if not requests:
        return counts
    # The article text exists only inside `requests`, in memory, until this call sends it.
    batch = client.messages.batches.create(requests=requests)
    requests.clear()
    conn.execute("INSERT INTO batches (id, stage, submitted_at, items, reserved, status) "
                 "VALUES (?, ?, ?, ?, ?, 'open')", (batch.id, stage, _now(), len(items), reserved))
    conn.executemany(
        "INSERT OR REPLACE INTO batch_items (entry_id, batch_id, max_tokens, image_url, status) "
        "VALUES (?, ?, ?, ?, 'submitted')", [(eid, batch.id, mt, img) for eid, mt, img in items])
    conn.commit()
    counts["submitted"] = len(items)
    print(f"Sent batch {batch.id}: {len(items)} items, worst case ${reserved:.2f} reserved.")
    return counts


# ---- collect -----------------------------------------------------------------------------

def _entry_id(custom_id: str) -> int | None:
    if custom_id.startswith(CUSTOM_ID_PREFIX) and custom_id[len(CUSTOM_ID_PREFIX):].isdigit():
        return int(custom_id[len(CUSTOM_ID_PREFIX):])
    return None


def adopt_orphans(conn: sqlite3.Connection, client) -> list[str]:
    """Find finished batches in the workspace that we have no record of. If every request
    id in one is ours (bf-e<entry id>), it was sent by a run that crashed before saving it:
    record it so collect stores its results and their cost. Otherwise mark it not ours."""
    known = {r[0] for r in conn.execute("SELECT id FROM batches")}
    adopted = []
    for i, b in enumerate(client.messages.batches.list(limit=50)):
        if i >= 50:
            break
        if b.id in known or b.processing_status != "ended":
            continue
        ids = [_entry_id(r.custom_id) for r in client.messages.batches.results(b.id)]
        stages = {r[0] for r in conn.execute(
            f"SELECT DISTINCT backfill_stage FROM entries WHERE id IN ({','.join('?' * len(ids))})",
            [i for i in ids if i is not None])} if ids and None not in ids else set()
        if ids and None not in ids and len(stages) == 1:
            stage = stages.pop()
            conn.execute("INSERT INTO batches (id, stage, submitted_at, items, reserved, status) "
                         "VALUES (?, ?, ?, ?, 0, 'open')", (b.id, stage, _now(), len(ids)))
            conn.executemany(
                "INSERT OR IGNORE INTO batch_items (entry_id, batch_id, max_tokens, status) "
                "VALUES (?, ?, ?, 'submitted')", [(eid, b.id, BATCH_MAX_TOKENS) for eid in ids])
            adopted.append(b.id)
            print(f"Adopted batch {b.id} ({len(ids)} items): sent by a run that didn't record it.")
        else:
            conn.execute("INSERT INTO batches (id, stage, submitted_at, items, reserved, status, "
                         "collected_at) VALUES (?, ?, ?, ?, 0, 'collected', ?)",
                         (b.id, NOT_OURS, _now(), len(ids), _now()))
        conn.commit()
    return adopted


def collect(conn: sqlite3.Connection, client, budgets: dict[str, Budget]) -> Counter:
    """Store the results of every open batch that has finished. Safe to run again after a
    crash: an item already handled from this batch is skipped, cost included."""
    counts = Counter()
    adopt_orphans(conn, client)
    for (batch_id, stage) in conn.execute(
            "SELECT id, stage FROM batches WHERE status = 'open' ORDER BY submitted_at").fetchall():
        b = client.messages.batches.retrieve(batch_id)
        if b.processing_status != "ended":
            counts["still processing"] += 1
            continue
        budget = budgets.get(stage) or Budget(conn, "backfill-classify", pool=POOL, stage=stage)
        for r in client.messages.batches.results(batch_id):
            eid = _entry_id(r.custom_id)
            item = conn.execute("SELECT * FROM batch_items WHERE entry_id = ?", (eid,)).fetchone()
            mine = item is not None and item["batch_id"] == batch_id
            if mine and item["status"] != "submitted":
                continue  # handled by an earlier collect of this batch
            result = r.result
            if result.type == "succeeded":
                budget.record(result.message.usage, result.message.model, entry_id=eid, batch=True)
            if not mine or conn.execute("SELECT 1 FROM articles WHERE entry_id = ?", (eid,)).fetchone():
                conn.commit()  # cost only: this entry was handled elsewhere
                counts["duplicate"] += 1
                continue
            counts[_store_result(conn, eid, item, result)] += 1
            conn.commit()
        conn.execute("UPDATE batches SET status = 'collected', collected_at = ? WHERE id = ?",
                     (_now(), batch_id))
        conn.commit()
        counts["batches collected"] += 1
        try:
            client.messages.batches.delete(batch_id)
        except anthropic.APIError as exc:
            print(f"Could not delete batch {batch_id} on Anthropic's side: {exc}")
    return counts


def _store_result(conn: sqlite3.Connection, eid: int, item, result) -> str:
    if result.type == "succeeded":
        message = result.message
        try:
            projects = parse_answer(message)
        except (Refused, CutOff) as exc:
            _set_item(conn, eid, "retry_sync")
            return "refused" if isinstance(exc, Refused) else "cut off"
        except ClassifyFailed as exc:
            return f"bad answer, {_fail(conn, eid, str(exc))}"
        db.insert_classification(conn, eid, basis="full_text", fetch_status="ok",
                                 image_url=item["image_url"], model=message.model,
                                 prompt_version=CLASSIFY_PROMPT_VERSION, projects=projects)
        db.clear_failure(conn, eid, "classify")
        _set_item(conn, eid, "done")
        return "classified"
    if result.type == "errored":
        err = getattr(getattr(result, "error", None), "error", None)
        kind = getattr(err, "type", "error")
        # An invalid request is a bug in our code: sending it again won't help.
        return f"errored, {_fail(conn, eid, f'{kind}: {getattr(err, 'message', '')}', at_once=kind == 'invalid_request_error')}"
    return f"{result.type}, {_fail(conn, eid, f'batch item {result.type}')}"  # expired / canceled


# ---- synchronous retry of refused or cut-off items ---------------------------------------

def retry_sync(conn: sqlite3.Connection, stage: str, client, budget: Budget,
               deadline: float | None = None) -> Counter:
    """Items a batch couldn't finish: fetch the page again and use the normal call, which has
    server-side fallback and a 16k max_tokens. A refusal here sets the entry aside."""
    counts = Counter()
    for entry in conn.execute(
            """SELECT e.* FROM entries e JOIN batch_items b ON b.entry_id = e.id
               WHERE b.status = 'retry_sync' AND e.backfill_stage = ? ORDER BY e.id""",
            (stage,)).fetchall():
        if _out_of_time(deadline):
            break
        fetched = fetch_article(entry["url"])
        e = _apply_page_meta(conn, entry, fetched)
        if fetched.status != "ok":
            _store_fetch_failure(conn, entry["id"], fetched)
            _set_item(conn, entry["id"], "done")
            conn.commit()
            counts[f"fetch {fetched.status}"] += 1
            continue
        try:
            projects, model, _ = classify_entry(client, e, fetched.text, budget=budget,
                                                max_tokens=classify.RETRY_MAX_TOKENS)
        except BudgetExceeded as exc:
            print(stopped_message("backfill retry", exc))
            break
        except Refused as exc:
            _fail(conn, entry["id"], str(exc), at_once=True)
            conn.commit()
            counts["refused, set aside"] += 1
            continue
        except (anthropic.APIError, ClassifyFailed, json.JSONDecodeError) as exc:
            status = _fail(conn, entry["id"], str(exc))
            if status == "requeue":
                _set_item(conn, entry["id"], "retry_sync")  # try the synchronous call again
            conn.commit()
            counts[f"failed, {status}"] += 1
            continue
        finally:
            fetched.text = None
        db.insert_classification(conn, entry["id"], basis="full_text", fetch_status="ok",
                                 image_url=fetched.image_url, model=model,
                                 prompt_version=CLASSIFY_PROMPT_VERSION, projects=projects)
        db.clear_failure(conn, entry["id"], "classify")
        _set_item(conn, entry["id"], "done")
        conn.commit()
        counts["classified"] += 1
    return counts


# ---- status ------------------------------------------------------------------------------

def stage_status(conn: sqlite3.Connection, stage: str) -> dict:
    q = lambda sql: conn.execute(sql, (stage,)).fetchone()[0]  # noqa: E731
    base = "FROM entries e WHERE e.origin = 'backfill' AND e.backfill_stage = ?"
    s = {
        "entries": q(f"SELECT COUNT(*) {base}"),
        "untriaged": q(f"""SELECT COUNT(*) {base} AND NOT EXISTS (SELECT 1 FROM triage t
                           WHERE t.entry_id = e.id) AND {db._not_given_up('triage')}"""),
        "passed triage": q(f"""SELECT COUNT(*) {base} AND EXISTS (SELECT 1 FROM triage t
                               WHERE t.entry_id = e.id AND t.verdict IN ('yes', 'maybe'))"""),
        "classified": q(f"""SELECT COUNT(*) {base} AND EXISTS (SELECT 1 FROM articles a
                            WHERE a.entry_id = e.id AND a.fetch_status = 'ok')"""),
        "fetch failed": q(f"""SELECT COUNT(*) {base} AND EXISTS (SELECT 1 FROM articles a
                              WHERE a.entry_id = e.id AND a.fetch_status != 'ok')"""),
        "set aside": q(f"""SELECT COUNT(*) {base} AND NOT EXISTS (SELECT 1 FROM articles a
                           WHERE a.entry_id = e.id) AND NOT {db._not_given_up('classify')}"""),
        "open batches": q("SELECT COUNT(*) FROM batches WHERE status = 'open' AND stage = ?"),
        "waiting for a retry": q(f"""SELECT COUNT(*) {base} AND EXISTS (SELECT 1 FROM batch_items b
                                     WHERE b.entry_id = e.id AND b.status = 'retry_sync')"""),
        "yes projects": q(f"""SELECT COUNT(*) FROM projects p JOIN entries e ON e.id = p.entry_id
                              WHERE e.origin = 'backfill' AND e.backfill_stage = ?
                              AND p.verdict = 'yes'"""),
    }
    s["left to read"] = (s["passed triage"] - s["classified"] - s["fetch failed"] - s["set aside"])
    s["complete"] = (s["entries"] > 0 and s["untriaged"] == 0 and s["left to read"] == 0
                     and s["open batches"] == 0)
    return s


def print_status(conn: sqlite3.Connection, stage: str) -> dict:
    s = stage_status(conn, stage)
    spent = conn.execute("SELECT COALESCE(SUM(cost), 0) FROM api_spend WHERE pool = 'backfill' "
                         "AND stage = ?", (stage,)).fetchone()[0]
    reserved = conn.execute("SELECT COALESCE(SUM(reserved), 0) FROM batches WHERE status = 'open' "
                            "AND stage = ?", (stage,)).fetchone()[0]
    lines = [f"## Backfill: {stage}", ""] + [f"- {k}: {v}" for k, v in s.items() if k != "complete"]
    lines += [f"- spent: ${spent:.2f} (plus ${reserved:.2f} reserved for open batches)",
              f"- complete: {'yes' if s['complete'] else 'no'}"]
    text = "\n".join(lines) + "\n"
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    return s


# ---- command line ------------------------------------------------------------------------

def run(conn: sqlite3.Connection, stage: str, client, limit: int | None, minutes: float) -> None:
    """One scheduled batch of work: discover once, triage, collect, retry, submit.
    limit (for trial runs) caps both the entries triaged and the pages fetched."""
    deadline = time.monotonic() + minutes * 60
    if not conn.execute("SELECT 1 FROM entries WHERE backfill_stage = ? LIMIT 1", (stage,)).fetchone():
        discover(conn, stage)
    triage_budget = Budget(conn, "backfill-triage", pool=POOL, stage=stage)
    budget = Budget(conn, "backfill-classify", pool=POOL, stage=stage)
    print("triage:", dict(triage(conn, stage, client, triage_budget, limit, deadline)))
    print("collect:", dict(collect(conn, client, {stage: budget})))
    print("retry:", dict(retry_sync(conn, stage, client, budget, deadline=deadline)))
    print("submit:", dict(submit(conn, stage, client, budget, limit=limit, deadline=deadline)))
    print("triage", triage_budget.summary())
    print("classify", budget.summary())


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 6 backfill.")
    parser.add_argument("command",
                        choices=["run", "discover", "triage", "collect", "submit", "status",
                                 "reset"])
    parser.add_argument("--stage", required=True, choices=sorted(sitemaps.STAGES))
    parser.add_argument("--limit", type=int,
                        help="triage: at most this many entries; submit: at most this many "
                             "pages fetched for the batch; run: both")
    parser.add_argument("--minutes", type=float, default=80,
                        help="run/triage/submit: stop starting new work after this long")
    parser.add_argument("--check-complete", action="store_true",
                        help="status: exit 0 if the stage is complete, 3 if not")
    parser.add_argument("--db", default=str(db.DEFAULT_DB), help="database file")
    args = parser.parse_args()

    fetch.MIN_HOST_DELAY = HOST_DELAY
    conn = db.connect(args.db)
    deadline = time.monotonic() + args.minutes * 60
    if args.command == "status":
        s = print_status(conn, args.stage)
        conn.close()
        if args.check_complete:
            sys.exit(0 if s["complete"] else 3)
        return
    if args.command == "discover":
        discover(conn, args.stage)
        conn.close()
        return
    if args.command == "reset":
        n = reset_old_results(conn, args.stage)
        print(f"reset: {n} entries classified before prompt v{CLASSIFY_PROMPT_VERSION} "
              "will be fetched and classified again")
        conn.close()
        return

    client = make_client()
    budget = Budget(conn, f"backfill-{'triage' if args.command == 'triage' else 'classify'}",
                    pool=POOL, stage=args.stage)
    if args.command == "run":
        run(conn, args.stage, client, args.limit, args.minutes)
    elif args.command == "triage":
        print(dict(triage(conn, args.stage, client, budget, args.limit, deadline)))
    elif args.command == "collect":
        print(dict(collect(conn, client, {args.stage: budget})))
    elif args.command == "submit":
        print(dict(submit(conn, args.stage, client, budget, args.limit, deadline)))
    if args.command != "run":
        print(budget.summary())
    conn.close()


if __name__ == "__main__":
    main()
