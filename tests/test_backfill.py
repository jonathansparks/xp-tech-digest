"""Stage 6 backfill tests. Each builds a small database in a temp folder; no network, no API."""

from datetime import datetime, timezone

import pytest

from xpdigest import db
from xpdigest.budget import Budget
from xpdigest.digest import load, render

SINCE = datetime(2026, 12, 10, tzinfo=timezone.utc)
UNTIL = datetime(2026, 12, 17, tzinfo=timezone.utc)
IN_WINDOW = "2026-12-12T10:00:00+00:00"


def project(title, verdict="yes"):
    return {"title": title, "verdict": verdict, "experience_type": "pop-up",
            "technologies": ["projection mapping"], "brand": None, "agency": None,
            "fabricator": None, "location": None, "project_year": None, "novelty": 3,
            "integration": 3, "craft": 3, "participation": 3, "build_notes": None,
            "summary": f"{title} summary. Second sentence."}


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "test.db")


def add(conn, url, origin="feed", published=IN_WINDOW, first_seen=IN_WINDOW, triage="yes",
        projects=(), basis="full_text", source="BizBash"):
    db.insert_entry(conn, {"url": url, "title": url, "summary": "s", "published_at": published,
                           "source": source, "feed_url": "f", "origin": origin})
    eid = conn.execute("SELECT id FROM entries WHERE url = ?", (url,)).fetchone()["id"]
    conn.execute("UPDATE entries SET first_seen_at = ? WHERE id = ?", (first_seen, eid))
    if triage:
        db.insert_triage(conn, eid, {"verdict": triage}, "m", 1)
    if projects:
        db.insert_classification(conn, eid, basis=basis,
                                 fetch_status="ok" if basis == "full_text" else "http_error",
                                 image_url=None, model="m", prompt_version=4,
                                 projects=list(projects))
    conn.commit()
    return eid


# ---------- test 5: the digest doesn't change when backfill entries are added ----------

def test_digest_is_identical_before_and_after_backfill(conn):
    add(conn, "https://feed/1", projects=[project("Feed yes")])
    add(conn, "https://feed/2", projects=[project("Feed maybe", "maybe")])
    add(conn, "https://feed/3", basis="feed_summary", projects=[project("Feed lead")])
    before = render(load(conn, SINCE, UNTIL), SINCE, UNTIL, "2026-W50")

    # The hard cases: a backfill entry dated inside the window, one with no date at all
    # (its date falls back to first_seen_at, which is "now" for a fresh backfill), and a
    # summary-only one that would otherwise show as a lead.
    add(conn, "https://bf/1", origin="backfill", projects=[project("Backfill in window")])
    add(conn, "https://bf/2", origin="backfill", published=None,
        projects=[project("Backfill undated")])
    add(conn, "https://bf/3", origin="backfill", basis="feed_summary",
        projects=[project("Backfill lead")])
    add(conn, "https://bf/4", origin="backfill", triage=None)
    after = render(load(conn, SINCE, UNTIL), SINCE, UNTIL, "2026-W50")

    assert "Backfill" not in after
    assert after == before


# ---------- test 6: the daily run doesn't see backfill entries or spend ----------

def test_daily_triage_skips_backfill_entries(conn):
    feed = add(conn, "https://feed/1", triage=None)
    add(conn, "https://bf/1", origin="backfill", triage=None)
    assert [e["id"] for e in db.entries_needing_triage(conn)] == [feed]


def test_daily_classify_skips_backfill_entries_even_by_id(conn):
    feed = add(conn, "https://feed/1")
    bf = add(conn, "https://bf/1", origin="backfill")
    assert [e["id"] for e in db.entries_needing_classification(conn)] == [feed]
    assert db.entries_needing_classification(conn, entry_ids=[bf]) == []


def test_daily_budget_ignores_backfill_spend(conn):
    class Usage:
        input_tokens, output_tokens = 1_000_000, 0  # $2.00 at Sonnet 5.5 prices

    backfill = Budget(conn, "classify", limit=1.00, pool="backfill")
    backfill.record(Usage(), "claude-sonnet-5-5")  # $2.00 of backfill spend today
    daily = Budget(conn, "classify", limit=1.00)
    assert daily.spent_today() == 0
    daily.check(0.99)  # would raise BudgetExceeded if backfill spend counted
    assert backfill.spent_today() == pytest.approx(2.00)


def test_old_database_gets_stage6_columns(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE entries (id INTEGER PRIMARY KEY, url TEXT NOT NULL UNIQUE, title TEXT,
            summary TEXT, published_at TEXT, source TEXT NOT NULL, feed_url TEXT NOT NULL,
            first_seen_at TEXT NOT NULL);
        INSERT INTO entries VALUES (1, 'https://a', 't', 's', NULL, 'X', 'f', '2026-01-01');
        CREATE TABLE triage (entry_id INTEGER PRIMARY KEY, verdict TEXT NOT NULL, reason TEXT,
            model TEXT NOT NULL, prompt_version INTEGER NOT NULL, triaged_at TEXT NOT NULL);
        CREATE TABLE api_spend (id INTEGER PRIMARY KEY, at TEXT NOT NULL, step TEXT NOT NULL,
            entry_id INTEGER, model TEXT NOT NULL, cost REAL NOT NULL);
    """)
    old.close()
    conn = db.connect(path)
    assert conn.execute("SELECT origin FROM entries").fetchone()[0] == "feed"
    for table, col in (("triage", "basis"), ("api_spend", "pool"), ("api_spend", "stage")):
        assert col in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
