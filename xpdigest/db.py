"""SQLite storage. Dedupe is enforced by the UNIQUE constraint on url."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "xpdigest.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id            INTEGER PRIMARY KEY,
    url           TEXT NOT NULL UNIQUE,
    title         TEXT,
    summary       TEXT,
    published_at  TEXT,
    source        TEXT NOT NULL,
    feed_url      TEXT NOT NULL,    -- for backfill entries: the sitemap or list they came from
    first_seen_at TEXT NOT NULL,
    -- Stage 6: 'feed' (daily ingest) or 'backfill' (sitemaps and hand-picked URLs).
    -- Backfill entries never appear in the digest or the daily triage and classify steps.
    origin        TEXT NOT NULL DEFAULT 'feed' CHECK (origin IN ('feed', 'backfill')),
    backfill_stage TEXT               -- Stage 6: bizbash / designboom; null for feed entries
);

-- Pass 1 (Haiku) result. One row per entry; no row means not yet triaged.
CREATE TABLE IF NOT EXISTS triage (
    entry_id       INTEGER PRIMARY KEY REFERENCES entries(id),
    verdict        TEXT NOT NULL CHECK (verdict IN ('yes', 'no', 'maybe')),
    reason         TEXT,
    model          TEXT NOT NULL,
    prompt_version INTEGER NOT NULL,
    triaged_at     TEXT NOT NULL,
    -- Stage 6: what the verdict was based on. feed_summary: title and feed summary (daily);
    -- url: the URL path only (backfill); rule: a fixed rule, no model call (backfill).
    basis          TEXT NOT NULL DEFAULT 'feed_summary'
                   CHECK (basis IN ('feed_summary', 'url', 'rule'))
);

-- Pass 2 (Sonnet) bookkeeping. One row per entry read in full; no row means not yet done.
-- The article text itself is never stored.
CREATE TABLE IF NOT EXISTS articles (
    entry_id       INTEGER PRIMARY KEY REFERENCES entries(id),
    basis          TEXT NOT NULL CHECK (basis IN ('full_text', 'feed_summary')),
    fetch_status   TEXT NOT NULL
                   CHECK (fetch_status IN ('ok', 'robots_disallowed', 'http_error', 'no_text')),
    image_url      TEXT,
    model          TEXT NOT NULL,
    prompt_version INTEGER NOT NULL,
    classified_at  TEXT NOT NULL
);

-- Pass 2 result. One row per project; a roundup article gives several rows.
CREATE TABLE IF NOT EXISTS projects (
    id              INTEGER PRIMARY KEY,
    entry_id        INTEGER NOT NULL REFERENCES entries(id),
    position        INTEGER NOT NULL,
    title           TEXT,
    verdict         TEXT NOT NULL CHECK (verdict IN ('yes', 'no', 'maybe')),
    experience_type TEXT,
    technologies    TEXT NOT NULL,  -- JSON list of tags
    brand           TEXT,
    agency          TEXT,
    fabricator      TEXT,
    location        TEXT,
    project_year    INTEGER,
    novelty         INTEGER CHECK (novelty BETWEEN 1 AND 5),
    integration     INTEGER CHECK (integration BETWEEN 1 AND 5),
    craft           INTEGER CHECK (craft BETWEEN 1 AND 5),
    participation   INTEGER CHECK (participation BETWEEN 1 AND 5),
    build_notes     TEXT,
    summary         TEXT NOT NULL,
    -- Prompt v6 fields. modality: JSON list from a fixed set, a filter facet only.
    modality        TEXT,
    entity_type     TEXT,
    off_the_shelf   INTEGER,          -- 1 / 0; null for verdict no or not yet scored on v6
    source_detail   TEXT,             -- full / partial / thin
    venue           TEXT,
    -- How the current scores were made: full_text (classified from the article) or
    -- stored_fields (rescored from this row's stored fields, no fetch); score_version is
    -- the prompt version. Null for rows scored before v6.
    score_basis     TEXT,
    score_version   INTEGER,
    UNIQUE (entry_id, position)
);

-- Stage 5: one row per API call, so the daily cost limit counts every run of the day.
CREATE TABLE IF NOT EXISTS api_spend (
    id       INTEGER PRIMARY KEY,
    at       TEXT NOT NULL,      -- UTC timestamp
    step     TEXT NOT NULL,      -- triage / classify
    entry_id INTEGER,
    model    TEXT NOT NULL,
    cost     REAL NOT NULL,      -- US dollars
    pool     TEXT NOT NULL DEFAULT 'daily',  -- Stage 6: 'daily' or 'backfill'; separate limits
    stage    TEXT                -- Stage 6: backfill stage (bizbash / designboom), else null
);

-- Stage 5: one row per feed per ingest run, for the source health check.
CREATE TABLE IF NOT EXISTS feed_checks (
    id         INTEGER PRIMARY KEY,
    checked_at TEXT NOT NULL,
    source     TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN ('ok', 'failed')),
    error      TEXT,
    seen       INTEGER,
    new        INTEGER
);

-- Stage 5: entries whose API call failed. After MAX_FAILURES they are set aside instead
-- of being paid for again every day.
CREATE TABLE IF NOT EXISTS failures (
    entry_id   INTEGER NOT NULL REFERENCES entries(id),
    step       TEXT NOT NULL,     -- triage / classify
    count      INTEGER NOT NULL,
    last_error TEXT,
    last_at    TEXT NOT NULL,
    PRIMARY KEY (entry_id, step)
);

-- Stage 6: one row per Message Batch sent for backfill classification. reserved is the
-- worst-case cost counted against the limits until the results are collected and the
-- real cost is recorded in api_spend.
CREATE TABLE IF NOT EXISTS batches (
    id           TEXT PRIMARY KEY,   -- the API's batch id (msgbatch_...)
    stage        TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    items        INTEGER NOT NULL,
    reserved     REAL NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('open', 'collected')),
    collected_at TEXT
);

-- Stage 6: one row per backfill entry sent in a batch. The article text is not stored:
-- if an item has to be redone, the page is fetched again.
CREATE TABLE IF NOT EXISTS batch_items (
    entry_id   INTEGER PRIMARY KEY REFERENCES entries(id),
    batch_id   TEXT NOT NULL REFERENCES batches(id),
    max_tokens INTEGER NOT NULL,
    image_url  TEXT,
    status     TEXT NOT NULL
               CHECK (status IN ('submitted', 'done', 'retry_sync', 'requeue', 'set_aside'))
);
"""

MAX_FAILURES = 2  # an entry that failed this many times is skipped until reset by hand


def connect(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row  # rows can be read by column name: row["title"]
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a table was first created. CREATE TABLE IF NOT EXISTS
    leaves an existing table as it is, so new columns are added here."""
    project_cols = {r["name"] for r in conn.execute("PRAGMA table_info(projects)")}
    if "title" not in project_cols:  # prompt v3
        conn.execute("ALTER TABLE projects ADD COLUMN title TEXT")
        conn.commit()
    if "project_year" not in project_cols:  # prompt v4
        conn.execute("ALTER TABLE projects ADD COLUMN project_year INTEGER")
        conn.commit()
    # Stage 6 columns. ALTER TABLE can't add a CHECK to an existing table, so old databases
    # get the column without it; the code only ever writes the allowed values.
    for table, column, ddl in (
            ("entries", "origin", "TEXT NOT NULL DEFAULT 'feed'"),
            ("entries", "backfill_stage", "TEXT"),
            ("triage", "basis", "TEXT NOT NULL DEFAULT 'feed_summary'"),
            ("api_spend", "pool", "TEXT NOT NULL DEFAULT 'daily'"),
            ("api_spend", "stage", "TEXT"),
            # prompt v6
            ("projects", "modality", "TEXT"),
            ("projects", "entity_type", "TEXT"),
            ("projects", "off_the_shelf", "INTEGER"),
            ("projects", "source_detail", "TEXT"),
            ("projects", "venue", "TEXT"),
            ("projects", "score_basis", "TEXT"),
            ("projects", "score_version", "INTEGER")):
        if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            conn.commit()


def insert_entry(conn: sqlite3.Connection, entry: dict) -> bool:
    """Insert one entry. Returns True if it was new, False if the URL already existed."""
    cur = conn.execute(
        """INSERT OR IGNORE INTO entries
           (url, title, summary, published_at, source, feed_url, first_seen_at, origin,
            backfill_stage)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            entry["url"],
            entry.get("title"),
            entry.get("summary"),
            entry.get("published_at"),
            entry["source"],
            entry["feed_url"],
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            entry.get("origin", "feed"),
            entry.get("backfill_stage"),
        ),
    )
    return cur.rowcount == 1


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record_feed_check(conn: sqlite3.Connection, source: str, *, error: str | None = None,
                      seen: int | None = None, new: int | None = None) -> None:
    conn.execute(
        """INSERT INTO feed_checks (checked_at, source, status, error, seen, new)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (_now(), source, "failed" if error else "ok", error, seen, new),
    )


def record_failure(conn: sqlite3.Connection, entry_id: int, step: str, error: str) -> int:
    """Count one failed API call for an entry. Returns the new count. Caller commits."""
    conn.execute(
        """INSERT INTO failures (entry_id, step, count, last_error, last_at) VALUES (?, ?, 1, ?, ?)
           ON CONFLICT (entry_id, step) DO UPDATE SET
               count = count + 1, last_error = excluded.last_error, last_at = excluded.last_at""",
        (entry_id, step, error[:500], _now()),
    )
    return conn.execute("SELECT count FROM failures WHERE entry_id = ? AND step = ?",
                        (entry_id, step)).fetchone()[0]


def clear_failure(conn: sqlite3.Connection, entry_id: int, step: str) -> None:
    conn.execute("DELETE FROM failures WHERE entry_id = ? AND step = ?", (entry_id, step))


def _not_given_up(step: str) -> str:
    """SQL condition: the entry hasn't failed MAX_FAILURES times at this step."""
    return (f"""NOT EXISTS (SELECT 1 FROM failures f WHERE f.entry_id = e.id
                AND f.step = '{step}' AND f.count >= {MAX_FAILURES})""")


def entries_needing_triage(conn: sqlite3.Connection, limit: int | None = None) -> list[sqlite3.Row]:
    """Feed entries with no triage row yet, oldest first. Entries set aside after repeated
    failures are left out. Backfill entries are triaged by xpdigest.backfill instead."""
    sql = f"""SELECT e.* FROM entries e
             LEFT JOIN triage t ON t.entry_id = e.id
             WHERE t.entry_id IS NULL AND e.origin = 'feed' AND {_not_given_up('triage')}
             ORDER BY e.id"""
    params: tuple = ()
    if limit is not None:
        sql += " LIMIT ?"
        params = (limit,)
    return conn.execute(sql, params).fetchall()


def insert_triage(conn: sqlite3.Connection, entry_id: int, result: dict,
                  model: str, prompt_version: int, basis: str = "feed_summary") -> None:
    conn.execute(
        """INSERT INTO triage (entry_id, verdict, reason, model, prompt_version, triaged_at,
                               basis)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (entry_id, result["verdict"], result.get("reason"), model, prompt_version,
         datetime.now(timezone.utc).isoformat(timespec="seconds"), basis),
    )


PROJECT_FIELDS = ("title", "verdict", "experience_type", "technologies", "brand", "agency", "fabricator",
                  "location", "project_year", "novelty", "integration", "craft", "participation",
                  "build_notes", "summary")
V6_FIELDS = ("modality", "entity_type", "off_the_shelf", "source_detail", "venue")


def v6_values(p: dict) -> list:
    """The v6 fields of a validated project, as stored: modality as JSON, off_the_shelf as 1/0."""
    ots = p.get("off_the_shelf")
    return [json.dumps(p.get("modality") or []), p.get("entity_type"),
            None if ots is None else int(ots), p.get("source_detail"), p.get("venue")]


def entries_needing_classification(conn: sqlite3.Connection, limit: int | None = None,
                                   entry_ids: list[int] | None = None,
                                   reclassify_below: int | None = None) -> list[sqlite3.Row]:
    """Feed entries triaged yes or maybe that have no articles row yet, oldest first.
    Backfill entries are never returned, even by id: they go through xpdigest.backfill.
    reclassify_below: also pick entries whose articles row came from an older prompt
    version than this. entry_ids narrows the choice to those entries."""
    sql = """SELECT e.*, t.verdict AS triage_verdict FROM entries e
             JOIN triage t ON t.entry_id = e.id
             LEFT JOIN articles a ON a.entry_id = e.id
             WHERE t.verdict IN ('yes', 'maybe') AND e.origin = 'feed'"""
    params: list = []
    if reclassify_below is not None:
        sql += " AND (a.entry_id IS NULL OR a.prompt_version < ?)"
        params.append(reclassify_below)
    else:
        sql += " AND a.entry_id IS NULL"
    if entry_ids:
        # Naming an entry by id retries it even if it was set aside after failures.
        sql += f" AND e.id IN ({','.join('?' * len(entry_ids))})"
        params += entry_ids
    else:
        sql += " AND " + _not_given_up("classify")
    sql += " ORDER BY e.id"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def insert_classification(conn: sqlite3.Connection, entry_id: int, *, basis: str,
                          fetch_status: str, image_url: str | None, model: str,
                          prompt_version: int, projects: list[dict]) -> None:
    """Store one articles row and its projects rows. If the entry was classified before,
    its old projects rows are deleted and its articles row is updated, all in the same
    transaction: on any error everything is rolled back and the old result stays.
    Caller commits."""
    try:
        conn.execute("DELETE FROM projects WHERE entry_id = ?", (entry_id,))
        conn.execute(
            """INSERT INTO articles (entry_id, basis, fetch_status, image_url, model,
                                     prompt_version, classified_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (entry_id) DO UPDATE SET
                   basis = excluded.basis, fetch_status = excluded.fetch_status,
                   image_url = excluded.image_url, model = excluded.model,
                   prompt_version = excluded.prompt_version,
                   classified_at = excluded.classified_at""",
            (entry_id, basis, fetch_status, image_url, model, prompt_version,
             datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
        v6 = prompt_version >= 6
        fields = PROJECT_FIELDS + (V6_FIELDS + ("score_basis", "score_version") if v6 else ())
        for position, p in enumerate(projects):
            values = [json.dumps(p[f]) if f == "technologies" else p[f] for f in PROJECT_FIELDS]
            if v6:
                values += v6_values(p) + ["full_text", prompt_version]
            conn.execute(
                f"""INSERT INTO projects (entry_id, position, {', '.join(fields)})
                    VALUES (?, ?, {', '.join('?' * len(fields))})""",
                (entry_id, position, *values),
            )
    except Exception:
        conn.rollback()
        raise
