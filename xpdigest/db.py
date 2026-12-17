"""SQLite storage. Dedupe is enforced by the UNIQUE constraint on url."""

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
    feed_url      TEXT NOT NULL,
    first_seen_at TEXT NOT NULL
);

-- Pass 1 (Haiku) result. One row per entry; no row means not yet triaged.
CREATE TABLE IF NOT EXISTS triage (
    entry_id       INTEGER PRIMARY KEY REFERENCES entries(id),
    verdict        TEXT NOT NULL CHECK (verdict IN ('yes', 'no', 'maybe')),
    reason         TEXT,
    model          TEXT NOT NULL,
    prompt_version INTEGER NOT NULL,
    triaged_at     TEXT NOT NULL
);
"""


def connect(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row  # rows can be read by column name: row["title"]
    conn.executescript(SCHEMA)
    return conn


def insert_entry(conn: sqlite3.Connection, entry: dict) -> bool:
    """Insert one entry. Returns True if it was new, False if the URL already existed."""
    cur = conn.execute(
        """INSERT OR IGNORE INTO entries
           (url, title, summary, published_at, source, feed_url, first_seen_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            entry["url"],
            entry.get("title"),
            entry.get("summary"),
            entry.get("published_at"),
            entry["source"],
            entry["feed_url"],
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        ),
    )
    return cur.rowcount == 1


def entries_needing_triage(conn: sqlite3.Connection, limit: int | None = None) -> list[sqlite3.Row]:
    """Entries with no triage row yet, oldest first."""
    sql = """SELECT e.* FROM entries e
             LEFT JOIN triage t ON t.entry_id = e.id
             WHERE t.entry_id IS NULL
             ORDER BY e.id"""
    params: tuple = ()
    if limit is not None:
        sql += " LIMIT ?"
        params = (limit,)
    return conn.execute(sql, params).fetchall()


def insert_triage(conn: sqlite3.Connection, entry_id: int, result: dict,
                  model: str, prompt_version: int) -> None:
    conn.execute(
        """INSERT INTO triage (entry_id, verdict, reason, model, prompt_version, triaged_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (entry_id, result["verdict"], result.get("reason"), model, prompt_version,
         datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )
