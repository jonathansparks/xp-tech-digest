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
"""


def connect(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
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
