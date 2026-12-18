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


# ---------- step 2: sitemaps, page meta, URL triage ----------

import gzip
import json
from datetime import date
from types import SimpleNamespace

from xpdigest import backfill, sitemaps
from xpdigest.fetch import page_meta
from xpdigest.prompts import TRIAGE_URL_SYSTEM, triage_url_message

URLSET = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://www.bizbash.com/event-tech/old-story</loc><lastmod>2024-12-03T10:45:00.000Z</lastmod></url>
  <url><loc>https://www.bizbash.com/experiential-marketing/new-story</loc><lastmod>2025-01-30T10:00:00.000Z</lastmod></url>
</urlset>"""

INDEX_WITH_CDATA = b"""<?xml version="1.0"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc><![CDATA[https://example.com/a.xml]]></loc><lastmod><![CDATA[2025-06-17]]></lastmod></sitemap>
</sitemapindex>"""


def test_parse_sitemap_handles_namespaces_cdata_and_gzip():
    assert sitemaps.parse_sitemap(URLSET)[1] == (
        "https://www.bizbash.com/experiential-marketing/new-story", "2025-01-30T10:00:00.000Z")
    assert sitemaps.parse_sitemap(INDEX_WITH_CDATA) == [("https://example.com/a.xml", "2025-06-17")]
    assert sitemaps.parse_sitemap(gzip.compress(URLSET)) == sitemaps.parse_sitemap(URLSET)


def test_bizbash_months_and_window():
    months = sitemaps.bizbash_sitemaps(date(2024, 12, 18), date(2025, 2, 1))
    assert months == ["https://www.bizbash.com/article/archive/2024/december.xml",
                      "https://www.bizbash.com/article/archive/2025/january.xml",
                      "https://www.bizbash.com/article/archive/2025/february.xml"]
    found = sitemaps.bizbash_select(sitemaps.parse_sitemap(URLSET), date(2024, 12, 18), "sm")
    assert [f.url for f in found] == ["https://www.bizbash.com/experiential-marketing/new-story"]


def test_designboom_date_from_slug_else_lastmod():
    rows = [("https://www.designboom.com/art/kinetic-01-21-2025/", "2025-11-06T11:19:16+00:00"),
            ("https://www.designboom.com/art/old-piece-08-01-2024/", "2026-01-01T00:00:00+00:00"),
            ("https://www.designboom.com/architecture/no-date-in-slug/", "2026-03-02T00:00:00+00:00"),
            ("https://www.designboom.com/art/bad-date-13-40-2024/", "2024-08-01T00:00:00+00:00"),
            ("https://www.designboom.com/art/typo-year-03-02-3019/", "2025-03-04T00:00:00+00:00")]
    found = sitemaps.designboom_select(rows, date(2024, 12, 18), "sm")
    assert [(f.url.rstrip("/").rsplit("/", 1)[-1], f.published_at) for f in found] == [
        ("kinetic-01-21-2025", "2025-01-21"), ("no-date-in-slug", "2026-03-02"),
        ("typo-year-03-02-3019", "2025-03-04")]


def test_page_meta_keeps_apostrophes():
    # The planning sample's regex cut BizBash titles at the apostrophe ("Winners of BizBash").
    page = ('<html><head><title>x</title>'
            '<meta property="og:title" content="Winners of BizBash&#x27;s 13th Annual Awards">'
            '<meta name="description" content="Here\'s who won, and why it mattered.">'
            '<meta property="article:published_time" content="2025-12-08T15:17:58.000Z">'
            '</head></html>')
    meta = page_meta(page)
    assert meta.title == "Winners of BizBash's 13th Annual Awards"
    assert meta.description == "Here's who won, and why it mattered."
    assert meta.published_at == "2025-12-08T15:17:58.000Z"


def test_url_triage_message_has_no_title_or_summary():
    msg = triage_url_message({"source": "BizBash", "published_at": "2025-12-08T15:17:58Z",
                              "url": "https://www.bizbash.com/event-tech/a-b-c"})
    assert "<url_path>event tech/a b c</url_path>" in msg and "<published>2025-12-08<" in msg
    assert "<title>" not in msg and "URL path" in TRIAGE_URL_SYSTEM


def test_discover_skips_urls_already_stored_from_the_feed(conn):
    add(conn, "https://www.bizbash.com/experiential-marketing/new-story")  # a feed entry
    found = sitemaps.bizbash_select(sitemaps.parse_sitemap(URLSET), date(2024, 12, 1), "sm")
    counts = backfill.store_found(conn, "bizbash", found)
    assert counts == {"new": 1, "already stored": 1}
    origins = dict(conn.execute("SELECT url, origin FROM entries").fetchall())
    assert origins["https://www.bizbash.com/experiential-marketing/new-story"] == "feed"
    assert origins["https://www.bizbash.com/event-tech/old-story"] == "backfill"


class FakeTriageClient:
    def __init__(self):
        self.calls = []
        usage = SimpleNamespace(input_tokens=300, output_tokens=20)
        response = SimpleNamespace(stop_reason="end_turn", usage=usage, model="claude-haiku-5-5",
                                   content=[SimpleNamespace(type="text", text=json.dumps(
                                       {"verdict": "maybe", "reason": "r"}))])
        self.messages = SimpleNamespace(create=lambda **kw: self.calls.append(kw) or response)


def test_triage_rules_skip_the_model_and_urls_use_the_url_prompt(conn):
    found = [sitemaps.Found("https://www.bizbash.com/industry-buzz/us-event-industry-news-for-august-7-2025",
                            "2025-08-07", "BizBash", "sm"),
             sitemaps.Found("https://www.eventmarketer.com/article/grand-ex-2026-google-cloud/",
                            None, "Event Marketer", sitemaps.HAND_PICKED),
             sitemaps.Found("https://www.bizbash.com/event-tech/new-tools", "2025-08-07", "BizBash", "sm"),
             sitemaps.Found("https://www.bizbash.com/event-production-planning/us-caesars-opens-and-more",
                            "2024-12-19", "BizBash", "sm")]
    backfill.store_found(conn, "bizbash", found)
    add(conn, "https://feed/untriaged", triage=None)  # a feed entry: not backfill's business
    client = FakeTriageClient()
    budget = Budget(conn, "backfill-triage", limit=1.0, pool="backfill", stage="bizbash")
    counts = backfill.triage(conn, "bizbash", client, budget)

    assert counts == {"rule": 3, "maybe": 1}
    assert len(client.calls) == 1 and client.calls[0]["system"] == TRIAGE_URL_SYSTEM
    rows = conn.execute("""SELECT e.url, t.basis, t.model FROM triage t
                           JOIN entries e ON e.id = t.entry_id ORDER BY e.id""").fetchall()
    assert [tuple(r) for r in rows] == [
        (found[0].url, "rule", "rule"), (found[1].url, "rule", "rule"),
        (found[2].url, "url", "claude-haiku-5-5"), (found[3].url, "rule", "rule")]
    assert [tuple(r) for r in conn.execute("SELECT pool, stage FROM api_spend")] == [
        ("backfill", "bizbash")]
    assert db.entries_needing_triage(conn)[0]["url"] == "https://feed/untriaged"


# ---------- step 3: stage caps, reservations, batch prices ----------

from xpdigest.budget import BudgetExceeded, call_cost


def open_batch(conn, batch_id, stage, reserved, submitted_at=None):
    from datetime import datetime, timezone
    conn.execute("INSERT INTO batches (id, stage, submitted_at, items, reserved, status) "
                 "VALUES (?, ?, ?, 1, ?, 'open')",
                 (batch_id, stage, submitted_at or datetime.now(timezone.utc).isoformat(), reserved))
    conn.commit()


def test_batch_price_is_half():
    assert call_cost(1_000_000, 1_000_000, "claude-sonnet-5-5", batch=True) == pytest.approx(6.00)
    assert call_cost(1_000_000, 1_000_000, "claude-sonnet-5-5") == pytest.approx(12.00)


def test_stage_cap_counts_spend_and_open_reservations(conn, monkeypatch):
    monkeypatch.setenv("XPD_BACKFILL_CAP_BIZBASH", "1.00")
    b = Budget(conn, "backfill-classify", limit=100, pool="backfill", stage="bizbash")
    open_batch(conn, "msgbatch_a", "bizbash", 0.60, submitted_at="2026-01-01T00:00:00+00:00")
    b.check(0.40)  # 0.60 reserved + 0.40 = the cap exactly: allowed
    with pytest.raises(BudgetExceeded, match="cap"):
        b.check(0.41)
    # Another stage's reservations don't count against this one.
    open_batch(conn, "msgbatch_b", "designboom", 5.00, submitted_at="2026-01-01T00:00:00+00:00")
    b.check(0.40)


def test_daily_limit_counts_todays_open_reservations(conn):
    b = Budget(conn, "backfill-classify", limit=1.00, pool="backfill", stage="bizbash")
    open_batch(conn, "msgbatch_today", "bizbash", 0.90)
    with pytest.raises(BudgetExceeded, match="today"):
        b.check(0.20)
    conn.execute("UPDATE batches SET status = 'collected'")  # results in: reservation released
    b.check(0.20)


def test_stage_without_a_cap_refuses_to_spend(conn, monkeypatch):
    monkeypatch.delenv("XPD_BACKFILL_CAP_DESIGNBOOM", raising=False)
    with pytest.raises(SystemExit, match="XPD_BACKFILL_CAP_DESIGNBOOM"):
        Budget(conn, "backfill-triage", pool="backfill", stage="designboom")
    monkeypatch.setenv("XPD_BACKFILL_CAP_DESIGNBOOM", "12")
    assert Budget(conn, "backfill-triage", pool="backfill", stage="designboom").cap == 12.0
