"""Prompt v6 passes over projects already stored (2026-12-21). Run once, by hand:

    python -m xpdigest.v6 rescore [--entry ID ...]   send a rescore batch (stored fields only)
    python -m xpdigest.v6 select                     plan the full-text pass (top 100 + thin)
    python -m xpdigest.v6 topup --wait 50            second full-text pass: entries now holding
                                                     top-100 projects not yet on v6
    python -m xpdigest.v6 full [--entry ID ...]      send the planned (or named) entries in full
    python -m xpdigest.v6 collect                    store every finished v6 batch
    python -m xpdigest.v6 status
    python -m xpdigest.v6 all [--wait 50]           rescore, collect, select, full, collect

Every command takes --db PATH (default: the normal database).

rescore: each yes/maybe project's stored title, summary, technologies, build notes, brand,
agency and experience type go to Sonnet through the Message Batches API with the v6 scoring
and tag rules. No article is fetched. Scores and tags are updated in place; the rows,
their ids and their other fields are kept.

full: the article is fetched again (robots.txt respected) and the entry is classified on
prompt v6 through a batch. Its old projects rows are replaced when the result is stored.
If the fetch fails, the old result is kept.

Spend goes to the backfill pool under stage "v6", with its own lifetime cap
(XPD_BACKFILL_CAP_V6, default in budget.py). Open batches count as spent until collected.
"""

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import anthropic

from xpdigest import classify, db, fetch, rank
from xpdigest.budget import Budget, BudgetExceeded, estimate_tokens, stopped_message, worst_case
from xpdigest.classify import (MODEL, BadText, ClassifyFailed, CutOff, Refused, check_text,
                               classify_entry, parse_answer, request_params, validate_scores,
                               validate_v6)
from xpdigest.digest import entry_date
from xpdigest.fetch import fetch_article
from xpdigest.prompts import (CLASSIFY_PROMPT_VERSION, CLASSIFY_SYSTEM, RESCORE_SCHEMA,
                              RESCORE_SYSTEM, classify_user_message, rescore_user_message)

STAGE = "v6"
POOL = "backfill"
RESCORE_PREFIX = "v6r-"
FULL_PREFIX = "v6f-e"
CHUNK = 20                       # projects per rescore request; an entry is never split
RESCORE_TOKENS_PER_PROJECT = 300  # max_tokens per project in a rescore answer, plus a base
RESCORE_BASE_TOKENS = 800
MAX_ATTEMPTS = 2                  # a rescore project or full entry that fails twice is left
TOP_N, THIN_TOP_N = 100, 200      # full pass: entries of the top 100, plus thin ones in the top 200

ITEMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS v6_items (
    id         INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL CHECK (kind IN ('rescore', 'full')),
    project_id INTEGER,              -- rescore: the project; full: null
    entry_id   INTEGER NOT NULL,
    batch_id   TEXT,
    custom_id  TEXT,
    image_url  TEXT,
    status     TEXT NOT NULL CHECK (status IN ('planned', 'submitted', 'done', 'requeue',
                                               'retry_sync', 'failed', 'skipped')),
    attempts   INTEGER NOT NULL DEFAULT 0,
    note       TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(ITEMS_SCHEMA)


def budget_for(conn: sqlite3.Connection, step: str) -> Budget:
    return Budget(conn, step, pool=POOL, stage=STAGE)


def _effort_params(system: str, schema: dict, user_message: str, max_tokens: int) -> dict:
    return {"model": MODEL, "max_tokens": max_tokens, "system": system,
            "messages": [{"role": "user", "content": user_message}],
            "output_config": {"effort": "low",
                              "format": {"type": "json_schema", "schema": schema}}}


# ---- rescore -----------------------------------------------------------------------------

def projects_to_rescore(conn: sqlite3.Connection, entry_ids: list[int] | None = None) -> list:
    """Yes/maybe projects never scored on v6, not already in a rescore batch or given up on."""
    sql = """SELECT p.* FROM projects p
             WHERE p.verdict IN ('yes', 'maybe') AND p.score_version IS NULL
               AND NOT EXISTS (SELECT 1 FROM v6_items i WHERE i.kind = 'rescore'
                               AND i.project_id = p.id AND i.status IN ('submitted', 'failed'))"""
    params: list = []
    if entry_ids:
        sql += f" AND p.entry_id IN ({','.join('?' * len(entry_ids))})"
        params += entry_ids
    return conn.execute(sql + " ORDER BY p.entry_id, p.position", params).fetchall()


def chunks(projects: list) -> list[list]:
    """Groups of at most CHUNK projects, keeping each entry's projects together."""
    by_entry: dict[int, list] = {}
    for p in projects:
        by_entry.setdefault(p["entry_id"], []).append(p)
    out, current = [], []
    for group in by_entry.values():
        if current and len(current) + len(group) > CHUNK:
            out.append(current)
            current = []
        current = current + group
    if current:
        out.append(current)
    return out


def rescore_max_tokens(n: int) -> int:
    return RESCORE_BASE_TOKENS + RESCORE_TOKENS_PER_PROJECT * n


def submit_rescore(conn: sqlite3.Connection, client, budget: Budget,
                   entry_ids: list[int] | None = None) -> Counter:
    counts = Counter()
    requests, planned, reserved = [], [], 0.0
    for i, group in enumerate(chunks(projects_to_rescore(conn, entry_ids))):
        message = rescore_user_message(group)
        max_tokens = rescore_max_tokens(len(group))
        worst = worst_case(estimate_tokens(RESCORE_SYSTEM, message), max_tokens, MODEL,
                           fallback=False, batch=True)
        try:
            budget.check(reserved + worst)
        except BudgetExceeded as exc:
            print(stopped_message("v6 rescore", exc))
            counts["stopped at limit"] = 1
            break
        custom_id = f"{RESCORE_PREFIX}{group[0]['id']}"  # unique: a project is in one chunk
        requests.append({"custom_id": custom_id,
                         "params": _effort_params(RESCORE_SYSTEM, RESCORE_SCHEMA, message, max_tokens)})
        planned.append((custom_id, group))
        reserved += worst
    if not requests:
        return counts
    batch = client.messages.batches.create(requests=requests)
    _record_batch(conn, batch.id, len(requests), reserved)
    for custom_id, group in planned:
        for p in group:
            again = conn.execute("UPDATE v6_items SET batch_id = ?, custom_id = ?, "
                                 "status = 'submitted', attempts = attempts + 1 "
                                 "WHERE kind = 'rescore' AND project_id = ? AND status = 'requeue'",
                                 (batch.id, custom_id, p["id"])).rowcount
            if not again:
                conn.execute("INSERT INTO v6_items (kind, project_id, entry_id, batch_id, "
                             "custom_id, status, attempts) VALUES ('rescore', ?, ?, ?, ?, "
                             "'submitted', 1)", (p["id"], p["entry_id"], batch.id, custom_id))
        counts["projects"] += len(group)
    conn.commit()
    counts["requests"] = len(requests)
    print(f"Sent rescore batch {batch.id}: {len(requests)} requests, {counts['projects']} "
          f"projects, worst case ${reserved:.2f} reserved.")
    return counts


def _record_batch(conn: sqlite3.Connection, batch_id: str, n: int, reserved: float) -> None:
    conn.execute("INSERT INTO batches (id, stage, submitted_at, items, reserved, status) "
                 "VALUES (?, ?, ?, ?, ?, 'open')", (batch_id, STAGE, _now(), n, reserved))


def update_scores(conn: sqlite3.Connection, project_id: int, s: dict) -> None:
    ots = s["off_the_shelf"]
    conn.execute(
        """UPDATE projects SET novelty = ?, integration = ?, craft = ?, participation = ?,
               modality = ?, entity_type = ?, off_the_shelf = ?, source_detail = ?, venue = ?,
               score_basis = 'stored_fields', score_version = ? WHERE id = ?""",
        (s["novelty"], s["integration"], s["craft"], s["participation"],
         json.dumps(s["modality"]), s["entity_type"], None if ots is None else int(ots),
         s["source_detail"], s["venue"], CLASSIFY_PROMPT_VERSION, project_id))


def _requeue(conn: sqlite3.Connection, item, note: str) -> str:
    status = "failed" if item["attempts"] >= MAX_ATTEMPTS else "requeue"
    conn.execute("UPDATE v6_items SET status = ?, note = ? WHERE id = ?", (status, note, item["id"]))
    return status


def store_rescore(conn: sqlite3.Connection, items: list, result) -> Counter:
    counts = Counter()
    if result.type != "succeeded":
        for it in items:
            counts[f"{result.type}, {_requeue(conn, it, f'batch item {result.type}')}"] += 1
        return counts
    message = result.message
    if message.stop_reason in ("max_tokens", "refusal"):
        for it in items:
            counts[f"{message.stop_reason}, {_requeue(conn, it, message.stop_reason)}"] += 1
        return counts
    try:
        answer = json.loads("".join(b.text for b in message.content if b.type == "text"))
        returned = {int(r["id"]): r for r in answer.get("projects", [])}
    except (json.JSONDecodeError, TypeError, KeyError, ValueError) as exc:
        for it in items:
            counts[f"bad answer, {_requeue(conn, it, str(exc)[:200])}"] += 1
        return counts
    for it in items:
        raw = returned.get(it["project_id"])
        if raw is None:
            counts[f"missing, {_requeue(conn, it, 'not in the answer')}"] += 1
            continue
        try:
            s = {**validate_scores(raw), **validate_v6(raw)}
            check_text({"venue": s["venue"]})
        except ClassifyFailed as exc:
            counts[f"invalid, {_requeue(conn, it, str(exc)[:200])}"] += 1
            continue
        update_scores(conn, it["project_id"], s)
        conn.execute("UPDATE v6_items SET status = 'done', note = NULL WHERE id = ?", (it["id"],))
        counts["rescored"] += 1
    return counts


# ---- full-text pass ----------------------------------------------------------------------

def select_full(conn: sqlite3.Connection, top_n: int = TOP_N, thin_top_n: int = THIN_TOP_N) -> list[int]:
    """Entries holding the top_n projects by the v6 rank, plus those holding a project with
    source_detail 'thin' in the top thin_top_n. Only entries read in full and not yet on v6."""
    rows = conn.execute(
        """SELECT p.*, e.published_at, e.first_seen_at FROM projects p
           JOIN entries e ON e.id = p.entry_id JOIN articles a ON a.entry_id = e.id
           WHERE p.verdict IN ('yes', 'maybe') AND p.score_version IS NOT NULL
             AND a.basis = 'full_text'""").fetchall()
    median = rank.median_craft(conn)
    projects = [dict(r, date=entry_date(r)) for r in rows]
    projects.sort(key=lambda p: rank.rank_key(p, median))
    chosen = []
    for i, p in enumerate(projects[:thin_top_n]):
        if i < top_n or p["source_detail"] == "thin":
            chosen.append(p["entry_id"])
    on_v6 = {r[0] for r in conn.execute(
        "SELECT entry_id FROM articles WHERE prompt_version >= ?", (CLASSIFY_PROMPT_VERSION,))}
    return [e for e in dict.fromkeys(chosen) if e not in on_v6]


def plan_full(conn: sqlite3.Connection, entry_ids: list[int]) -> int:
    n = 0
    for eid in entry_ids:
        if not conn.execute("SELECT 1 FROM v6_items WHERE kind = 'full' AND entry_id = ?",
                            (eid,)).fetchone():
            conn.execute("INSERT INTO v6_items (kind, entry_id, status) VALUES ('full', ?, 'planned')",
                         (eid,))
            n += 1
    conn.commit()
    return n


def submit_full(conn: sqlite3.Connection, client, budget: Budget) -> Counter:
    counts = Counter()
    requests, sent, reserved = [], [], 0.0
    items = conn.execute("SELECT * FROM v6_items WHERE kind = 'full' AND status IN "
                         "('planned', 'requeue') ORDER BY id").fetchall()
    for it in items:
        entry = conn.execute("SELECT * FROM entries WHERE id = ?", (it["entry_id"],)).fetchone()
        fetched = fetch_article(entry["url"])
        counts["fetched"] += 1
        if fetched.status != "ok":
            conn.execute("UPDATE v6_items SET status = 'skipped', note = ? WHERE id = ?",
                         (f"fetch {fetched.status}; old result kept", it["id"]))
            conn.commit()
            counts[f"fetch {fetched.status}"] += 1
            continue
        user_message = classify_user_message(entry, fetched.text)
        max_tokens = classify.answer_max_tokens(fetched.text)
        fetched.text = None
        worst = worst_case(estimate_tokens(CLASSIFY_SYSTEM, user_message), max_tokens, MODEL,
                           fallback=False, batch=True)
        try:
            budget.check(reserved + worst)
        except BudgetExceeded as exc:
            print(stopped_message("v6 full", exc))
            counts["stopped at limit"] = 1
            break
        custom_id = f"{FULL_PREFIX}{entry['id']}"
        requests.append({"custom_id": custom_id, "params": request_params(user_message, max_tokens)})
        sent.append((it["id"], custom_id, fetched.image_url))
        reserved += worst
    if not requests:
        return counts
    # The article text exists only inside `requests`, in memory, until this call sends it.
    batch = client.messages.batches.create(requests=requests)
    requests.clear()
    _record_batch(conn, batch.id, len(sent), reserved)
    for item_id, custom_id, image_url in sent:
        conn.execute("UPDATE v6_items SET status = 'submitted', batch_id = ?, custom_id = ?, "
                     "image_url = ?, attempts = attempts + 1 WHERE id = ?",
                     (batch.id, custom_id, image_url, item_id))
    conn.commit()
    counts["submitted"] = len(sent)
    print(f"Sent full-text batch {batch.id}: {len(sent)} entries, worst case ${reserved:.2f} reserved.")
    return counts


def _store_classification(conn, entry_id: int, image_url, model: str, projects: list[dict]) -> None:
    if image_url is None:
        old = conn.execute("SELECT image_url FROM articles WHERE entry_id = ?", (entry_id,)).fetchone()
        image_url = old["image_url"] if old else None
    db.insert_classification(conn, entry_id, basis="full_text", fetch_status="ok",
                             image_url=image_url, model=model,
                             prompt_version=CLASSIFY_PROMPT_VERSION, projects=projects)


def store_full(conn: sqlite3.Connection, item, result) -> str:
    if result.type != "succeeded":
        return f"{result.type}, {_requeue(conn, item, f'batch item {result.type}')}"
    message = result.message
    try:
        projects = parse_answer(message)
    except (Refused, CutOff, BadText) as exc:
        # Retried synchronously once the batch is marked collected, so its reservation no
        # longer counts against the cap.
        conn.execute("UPDATE v6_items SET status = 'retry_sync', note = ? WHERE id = ?",
                     (type(exc).__name__, item["id"]))
        return f"{type(exc).__name__}, retry queued"
    except ClassifyFailed as exc:
        return f"bad answer, {_requeue(conn, item, str(exc)[:200])}"
    _store_classification(conn, item["entry_id"], item["image_url"], message.model, projects)
    conn.execute("UPDATE v6_items SET status = 'done', note = NULL WHERE id = ?", (item["id"],))
    return "classified"


def retry_full_sync(conn, item, client, budget: Budget, why: str) -> str:
    """A refused, cut-off or JSON-in-text batch answer: once more synchronously, with
    fallback and 16k max_tokens. On failure the old result is kept."""
    entry = conn.execute("SELECT * FROM entries WHERE id = ?", (item["entry_id"],)).fetchone()
    fetched = fetch_article(entry["url"])
    if fetched.status != "ok":
        conn.execute("UPDATE v6_items SET status = 'skipped', note = ? WHERE id = ?",
                     (f"{why}; refetch {fetched.status}; old result kept", item["id"]))
        return f"{why}, refetch failed"
    try:
        projects, model, _ = classify_entry(client, entry, fetched.text, budget=budget,
                                            max_tokens=classify.RETRY_MAX_TOKENS,
                                            retry_bad_text=False)
    except (BudgetExceeded, anthropic.APIError, ClassifyFailed, json.JSONDecodeError) as exc:
        conn.execute("UPDATE v6_items SET status = 'failed', note = ? WHERE id = ?",
                     (f"{why}; sync retry: {str(exc)[:150]}; old result kept", item["id"]))
        return f"{why}, sync retry failed"
    finally:
        fetched.text = None
    _store_classification(conn, item["entry_id"], fetched.image_url, model, projects)
    conn.execute("UPDATE v6_items SET status = 'done', note = ? WHERE id = ?",
                 (f"{why}; sync retry", item["id"]))
    return f"{why}, retried"


# ---- collect, status ---------------------------------------------------------------------

def collect(conn: sqlite3.Connection, client) -> Counter:
    counts = Counter()
    budget = budget_for(conn, "v6-batch")
    sync_budget = budget_for(conn, "v6-sync")
    for (batch_id,) in conn.execute("SELECT id FROM batches WHERE stage = ? AND status = 'open' "
                                    "ORDER BY submitted_at", (STAGE,)).fetchall():
        b = client.messages.batches.retrieve(batch_id)
        if b.processing_status != "ended":
            counts["still processing"] += 1
            continue
        for r in client.messages.batches.results(batch_id):
            items = conn.execute("SELECT * FROM v6_items WHERE batch_id = ? AND custom_id = ? "
                                 "AND status = 'submitted'", (batch_id, r.custom_id)).fetchall()
            if not items:
                continue  # handled by an earlier collect
            if r.result.type == "succeeded":
                m = r.result.message
                eid = items[0]["entry_id"] if items[0]["kind"] == "full" else None
                budget.record(m.usage, m.model, entry_id=eid, batch=True)
            if items[0]["kind"] == "rescore":
                counts.update(store_rescore(conn, items, r.result))
            else:
                counts[store_full(conn, items[0], r.result)] += 1
            conn.commit()
        conn.execute("UPDATE batches SET status = 'collected', collected_at = ? WHERE id = ?",
                     (_now(), batch_id))
        conn.commit()
        counts["batches collected"] += 1
        try:
            client.messages.batches.delete(batch_id)
        except anthropic.APIError as exc:
            print(f"Could not delete batch {batch_id} on Anthropic's side: {exc}")
    for item in conn.execute("SELECT * FROM v6_items WHERE status = 'retry_sync' ORDER BY id").fetchall():
        counts[retry_full_sync(conn, item, client, sync_budget, item["note"] or "retry")] += 1
        conn.commit()
    print("batch", budget.summary())
    if sync_budget.calls:
        print("sync retry", sync_budget.summary())
    return counts


def wait_for_batches(conn: sqlite3.Connection, client, minutes: float) -> bool:
    """Poll the open v6 batches until all have ended or the time is up. True if all ended."""
    deadline = time.monotonic() + minutes * 60
    while True:
        open_ids = [r[0] for r in conn.execute(
            "SELECT id FROM batches WHERE stage = ? AND status = 'open'", (STAGE,))]
        running = [b for b in open_ids
                   if client.messages.batches.retrieve(b).processing_status != "ended"]
        if not running:
            return True
        if time.monotonic() >= deadline:
            print(f"Still processing after {minutes:g} minutes: {', '.join(running)}. "
                  "Run collect again later.")
            return False
        time.sleep(30)


def status(conn: sqlite3.Connection) -> dict:
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]  # noqa: E731
    s = {
        "yes/maybe projects": q("SELECT COUNT(*) FROM projects WHERE verdict IN ('yes', 'maybe')"),
        "scored on v6 from stored fields": q("SELECT COUNT(*) FROM projects WHERE score_basis = 'stored_fields'"),
        "scored on v6 from full text": q("SELECT COUNT(*) FROM projects WHERE score_basis = 'full_text'"),
        "not yet on v6": q("SELECT COUNT(*) FROM projects WHERE verdict IN ('yes', 'maybe') "
                           "AND score_version IS NULL"),
        "items": dict(conn.execute("SELECT kind || ' ' || status, COUNT(*) FROM v6_items "
                                   "GROUP BY 1").fetchall()),
        "open batches": q("SELECT COUNT(*) FROM batches WHERE stage = ? AND status = 'open'", STAGE),
        "spent": round(q("SELECT COALESCE(SUM(cost), 0) FROM api_spend WHERE stage = ?", STAGE), 3),
        "reserved": round(q("SELECT COALESCE(SUM(reserved), 0) FROM batches WHERE stage = ? "
                            "AND status = 'open'", STAGE), 3),
    }
    for k, v in s.items():
        print(f"- {k}: {v}")
    return s


def main() -> None:
    parser = argparse.ArgumentParser(description="Prompt v6 rescore and full-text passes.")
    parser.add_argument("command", choices=["rescore", "select", "full", "collect", "status", "all", "topup"])
    parser.add_argument("--wait", type=float, default=0,
                        help="collect/all: wait up to this many minutes for open batches to end")
    parser.add_argument("--entry", type=int, nargs="+", help="rescore/full: only these entries")
    parser.add_argument("--db", default=str(db.DEFAULT_DB), help="database file")
    args = parser.parse_args()

    fetch.MIN_HOST_DELAY = 2.0
    conn = db.connect(args.db)
    ensure_tables(conn)
    if args.command == "status":
        status(conn)
        return
    if args.command == "select":
        ids = select_full(conn)
        print(f"planned {plan_full(conn, ids)} new entries for the full-text pass "
              f"({len(ids)} selected): {ids}")
        return
    client = classify.make_client()
    budget = budget_for(conn, "v6-batch")
    if args.command == "rescore":
        print("rescore:", dict(submit_rescore(conn, client, budget, args.entry)))
    elif args.command == "full":
        if args.entry:
            plan_full(conn, args.entry)
        print("full:", dict(submit_full(conn, client, budget)))
    elif args.command == "collect":
        if args.wait:
            wait_for_batches(conn, client, args.wait)
        print("collect:", dict(collect(conn, client)))
    elif args.command == "all":
        # Each step only does what is left, so running "all" again after a stop resumes.
        wait = args.wait or 50
        print("collect earlier batches:", dict(collect(conn, client)))
        print("rescore:", dict(submit_rescore(conn, client, budget)))
        if not wait_for_batches(conn, client, wait):
            return
        print("collect:", dict(collect(conn, client)))
        if conn.execute("SELECT 1 FROM projects WHERE verdict IN ('yes', 'maybe') "
                        "AND score_version IS NULL AND id NOT IN (SELECT project_id FROM v6_items "
                        "WHERE kind = 'rescore' AND status = 'failed')").fetchone():
            print("Some projects are not rescored yet (stopped at the cap or requeued): "
                  "the full-text pass waits. Run again.")
            status(conn)
            return
        if not conn.execute("SELECT 1 FROM v6_items WHERE kind = 'full'").fetchone():
            ids = select_full(conn)
            print(f"full-text pass: {plan_full(conn, ids)} entries planned: {ids}")
        print("full:", dict(submit_full(conn, client, budget_for(conn, "v6-batch"))))
        if not wait_for_batches(conn, client, wait):
            return
        print("collect:", dict(collect(conn, client)))
        status(conn)
    elif args.command == "topup":
        # Second full-text pass (2026-12-21): the first was chosen from the rescore ranking,
        # and the order changed after it. Takes the entries now holding top-100 projects
        # that are still scored from stored fields only. Running it again resumes.
        wait = args.wait or 50
        print("collect earlier batches:", dict(collect(conn, client)))
        ids = select_full(conn, TOP_N, TOP_N)
        print(f"top-up: {plan_full(conn, ids)} entries planned: {ids}")
        print("full:", dict(submit_full(conn, client, budget)))
        if not wait_for_batches(conn, client, wait):
            return
        print("collect:", dict(collect(conn, client)))
        status(conn)
    print(budget.summary())
    conn.close()


if __name__ == "__main__":
    sys.exit(main())
