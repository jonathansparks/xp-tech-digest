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


def test_only_hand_picked_pages_skip_the_model_and_urls_use_the_url_prompt(conn):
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

    # Industry-news roundups go through URL triage like any other URL (rule dropped 2026-12-21).
    assert counts == {"rule": 1, "maybe": 3}
    assert len(client.calls) == 3 and all(c["system"] == TRIAGE_URL_SYSTEM for c in client.calls)
    rows = conn.execute("""SELECT e.url, t.basis, t.model FROM triage t
                           JOIN entries e ON e.id = t.entry_id ORDER BY e.id""").fetchall()
    assert [tuple(r) for r in rows] == [
        (found[0].url, "url", "claude-haiku-5-5"), (found[1].url, "rule", "rule"),
        (found[2].url, "url", "claude-haiku-5-5"), (found[3].url, "url", "claude-haiku-5-5")]
    assert [tuple(r) for r in conn.execute("SELECT pool, stage FROM api_spend")] == [
        ("backfill", "bizbash")] * 3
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


# ---------- step 4: batch submit, collect, retries (fake Message Batches client) ----------

from xpdigest.fetch import ArticleFetch, PageMeta

ANSWER = json.dumps({"projects": [project("Kinetic wall")]})
ARTICLE = "A kinetic wall of 120 servo louvres ripples as visitors walk past it. " * 40


def message(text=ANSWER, stop="end_turn", model="claude-sonnet-5-5"):
    return SimpleNamespace(stop_reason=stop, model=model, stop_details=None,
                           usage=SimpleNamespace(input_tokens=5000, output_tokens=500),
                           content=[SimpleNamespace(type="text", text=text)] if text else [])


def succeeded(msg=None):
    return SimpleNamespace(type="succeeded", message=msg or message())


def errored(kind="api_error"):
    return SimpleNamespace(type="errored", error=SimpleNamespace(
        error=SimpleNamespace(type=kind, message="boom")))


class FakeBatches:
    """Stands in for client.messages.batches. finish() decides each item's outcome."""

    def __init__(self):
        self.batches, self.deleted, self.sent = {}, [], []

    def create(self, requests):
        bid = f"msgbatch_{len(self.batches) + 1}"
        self.sent.append(list(requests))
        self.batches[bid] = {"status": "in_progress",
                             "ids": [r["custom_id"] for r in requests], "results": {}}
        return SimpleNamespace(id=bid)

    def finish(self, bid, outcome=lambda custom_id: succeeded()):
        b = self.batches[bid]
        b["status"] = "ended"
        b["results"] = {cid: outcome(cid) for cid in b["ids"]}

    def list(self, limit=20):
        return iter([SimpleNamespace(id=k, processing_status=v["status"])
                     for k, v in reversed(self.batches.items()) if k not in self.deleted])

    def retrieve(self, bid):
        return SimpleNamespace(id=bid, processing_status=self.batches[bid]["status"])

    def results(self, bid):
        return iter([SimpleNamespace(custom_id=c, result=r)
                     for c, r in self.batches[bid]["results"].items()])

    def delete(self, bid):
        self.deleted.append(bid)


class FakeClient:
    def __init__(self):
        self.messages = SimpleNamespace(batches=FakeBatches())
        self.sync_calls = 0


def fake_fetch(monkeypatch, status="ok"):
    def fetch_article(url):
        meta = PageMeta(title=f"Real title of {url}", description="Meta description.",
                        published_at="2025-06-01T10:00:00Z")
        if status != "ok":
            return ArticleFetch(status, None, None, meta if status == "no_text" else None)
        return ArticleFetch("ok", ARTICLE, "https://img/x.jpg", meta)
    monkeypatch.setattr(backfill, "fetch_article", fetch_article)


def backfill_entries(conn, n, stage="bizbash"):
    found = [sitemaps.Found(f"https://www.bizbash.com/event-tech/story-{i}", "2025-05-01",
                            "BizBash", "sm") for i in range(n)]
    backfill.store_found(conn, stage, found)
    ids = [r[0] for r in conn.execute("SELECT id FROM entries WHERE backfill_stage = ? ORDER BY id",
                                      (stage,))]
    for eid in ids:
        db.insert_triage(conn, eid, {"verdict": "maybe", "reason": "r"}, "m", 1, basis="url")
    conn.commit()
    return ids


def classify_budget(conn):
    return Budget(conn, "backfill-classify", limit=100, pool="backfill", stage="bizbash")


def test_submit_then_collect_classifies_and_records_batch_cost(conn, monkeypatch):
    fake_fetch(monkeypatch)
    ids = backfill_entries(conn, 3)
    client, budget = FakeClient(), classify_budget(conn)
    assert backfill.submit(conn, "bizbash", client, budget)["submitted"] == 3

    sent = client.messages.batches.sent[0]
    params = sent[0]["params"]
    assert "stream" not in params and "fallbacks" not in params
    assert params["output_config"]["format"]["type"] == "json_schema"
    assert params["output_config"]["effort"] == "low"
    assert BATCH_MIN <= params["max_tokens"] <= BATCH_MAX
    assert "<title>Real title of" in params["messages"][0]["content"]
    assert conn.execute("SELECT title, published_at FROM entries WHERE id = ?", (ids[0],)).fetchone()[0].startswith("Real title")
    assert backfill.stage_status(conn, "bizbash")["open batches"] == 1

    # Still processing: nothing collected, nothing sent again.
    assert backfill.collect(conn, client, {"bizbash": budget})["still processing"] == 1
    assert backfill.submit(conn, "bizbash", client, budget)["fetched"] == 0

    client.messages.batches.finish("msgbatch_1")
    counts = backfill.collect(conn, client, {"bizbash": budget})
    assert counts["classified"] == 3 and counts["batches collected"] == 1
    assert client.messages.batches.deleted == ["msgbatch_1"]
    # 5,000 in + 500 out at Sonnet batch prices ($1 / $5 per million) = $0.0075 each.
    assert budget.stage_spent() == pytest.approx(3 * 0.0075)
    assert budget.stage_reserved() == 0
    rows = conn.execute("SELECT basis, fetch_status, image_url FROM articles").fetchall()
    assert [tuple(r) for r in rows] == [("full_text", "ok", "https://img/x.jpg")] * 3

    # Collecting again (say, after a crash) changes nothing and records no more cost.
    conn.execute("UPDATE batches SET status = 'open'")
    backfill.collect(conn, client, {"bizbash": budget})
    assert budget.stage_spent() == pytest.approx(3 * 0.0075)
    assert conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 3


BATCH_MIN, BATCH_MAX = backfill.BATCH_MIN_TOKENS, backfill.BATCH_MAX_TOKENS


def test_fetch_failure_is_recorded_and_not_classified(conn, monkeypatch):
    fake_fetch(monkeypatch, status="http_error")
    backfill_entries(conn, 1)
    client = FakeClient()
    counts = backfill.submit(conn, "bizbash", client, classify_budget(conn))
    assert counts["fetch http_error"] == 1 and client.messages.batches.sent == []
    row = conn.execute("SELECT basis, fetch_status FROM articles").fetchone()
    assert tuple(row) == ("feed_summary", "http_error")
    assert conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 0
    assert backfill.stage_status(conn, "bizbash")["complete"]


def test_each_result_type_lands_in_the_right_state(conn, monkeypatch):
    fake_fetch(monkeypatch)
    ids = backfill_entries(conn, 6)
    client, budget = FakeClient(), classify_budget(conn)
    backfill.submit(conn, "bizbash", client, budget)
    outcomes = {
        f"bf-e{ids[0]}": succeeded(),
        f"bf-e{ids[1]}": succeeded(message(text=None, stop="refusal")),
        f"bf-e{ids[2]}": succeeded(message(text='{"projects": [', stop="max_tokens")),
        f"bf-e{ids[3]}": errored("api_error"),
        f"bf-e{ids[4]}": errored("invalid_request_error"),
        f"bf-e{ids[5]}": SimpleNamespace(type="expired"),
    }
    client.messages.batches.finish("msgbatch_1", lambda cid: outcomes[cid])
    backfill.collect(conn, client, {"bizbash": budget})
    status = dict(conn.execute("SELECT entry_id, status FROM batch_items").fetchall())
    assert [status[i] for i in ids] == ["done", "retry_sync", "retry_sync", "requeue",
                                       "set_aside", "requeue"]
    # The requeued ones go out again in the next batch; the others don't.
    backfill.submit(conn, "bizbash", client, budget)
    assert sorted(r["custom_id"] for r in client.messages.batches.sent[1]) == sorted(
        [f"bf-e{ids[3]}", f"bf-e{ids[5]}"])


def test_refused_item_is_retried_synchronously_with_fallback(conn, monkeypatch):
    fake_fetch(monkeypatch)
    ids = backfill_entries(conn, 2)
    client, budget = FakeClient(), classify_budget(conn)
    backfill.submit(conn, "bizbash", client, budget)
    client.messages.batches.finish("msgbatch_1", lambda cid: succeeded(message(text=None, stop="refusal")))
    backfill.collect(conn, client, {"bizbash": budget})

    calls = []

    def classify_entry(client, entry, text, budget=None, max_tokens=None, retry_bad_text=True):
        assert max_tokens == backfill.classify.RETRY_MAX_TOKENS and retry_bad_text is False
        calls.append(entry["id"])
        if entry["id"] == ids[1]:
            raise backfill.Refused("declined by every model")
        return [project("Recovered")], "claude-opus-4-8", None
    monkeypatch.setattr(backfill, "classify_entry", classify_entry)
    counts = backfill.retry_sync(conn, "bizbash", client, budget)
    assert calls == ids and counts == {"classified": 1, "refused, set aside": 1}
    status = dict(conn.execute("SELECT entry_id, status FROM batch_items").fetchall())
    assert status == {ids[0]: "done", ids[1]: "set_aside"}
    assert backfill.stage_status(conn, "bizbash")["complete"]


def test_orphan_batch_is_adopted_and_nothing_is_paid_for_twice(conn, monkeypatch):
    """Test 7: a run crashes after the batch is sent but before it is recorded."""
    fake_fetch(monkeypatch)
    ids = backfill_entries(conn, 2)
    client, budget = FakeClient(), classify_budget(conn)

    real_execute = conn.execute
    def crash_on_batch_insert(sql, *args):
        if sql.startswith("INSERT INTO batches"):
            raise RuntimeError("runner died")
        return real_execute(sql, *args)
    wrapped = SimpleNamespace(execute=crash_on_batch_insert, executemany=conn.executemany,
                              commit=conn.commit)
    with pytest.raises(RuntimeError):
        backfill.submit(wrapped, "bizbash", client, budget)
    assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0

    # Next run, batch still processing: submit refuses to send the same entries again.
    assert backfill.submit(conn, "bizbash", client, budget) == {"waiting": 1}
    assert len(client.messages.batches.sent) == 1

    # The batch ends: collect adopts it, stores both results once and records their cost.
    client.messages.batches.finish("msgbatch_1")
    counts = backfill.collect(conn, client, {"bizbash": budget})
    assert counts["classified"] == 2
    assert conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 2
    assert budget.stage_spent() == pytest.approx(2 * 0.0075)
    assert backfill.submit(conn, "bizbash", client, budget)["fetched"] == 0
    assert backfill.stage_status(conn, "bizbash")["complete"]


def test_a_batch_from_someone_else_is_left_alone(conn):
    client = FakeClient()
    client.messages.batches.create([{"custom_id": "other-app-1", "params": {}}])
    client.messages.batches.finish("msgbatch_1")
    backfill.collect(conn, client, {})
    row = conn.execute("SELECT stage, status FROM batches").fetchone()
    assert tuple(row) == (backfill.NOT_OURS, "collected")
    assert client.messages.batches.deleted == []


def test_cap_stops_submit_before_any_batch_is_sent(conn, monkeypatch):
    """Test 8: a stage cap smaller than one item's worst case sends nothing."""
    monkeypatch.setenv("XPD_BACKFILL_CAP_BIZBASH", "0.05")
    fake_fetch(monkeypatch)
    backfill_entries(conn, 3)
    client = FakeClient()
    budget = Budget(conn, "backfill-classify", limit=100, pool="backfill", stage="bizbash")
    # Each item: ~6k input tokens at $1/M plus 2,000-8,000 output tokens at $5/M = ~$0.016+.
    budget.conn.execute("INSERT INTO api_spend (at, step, model, cost, pool, stage) VALUES "
                        "('2026-01-01', 'x', 'm', 0.04, 'backfill', 'bizbash')")
    counts = backfill.submit(conn, "bizbash", client, budget)
    assert counts["stopped at limit"] == 1 and client.messages.batches.sent == []
    assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0


def test_status_check_complete_exit_codes(conn, monkeypatch, tmp_path):
    """Test 10: 0 when the stage is done, 3 while anything is left."""
    import sys as _sys
    path = tmp_path / "test.db"  # the conn fixture's file
    backfill_entries(conn, 1)
    conn.close()

    def exit_code():
        monkeypatch.setattr(_sys, "argv", ["backfill", "status", "--stage", "bizbash",
                                           "--check-complete", "--db", str(path)])
        with pytest.raises(SystemExit) as exc:
            backfill.main()
        return exc.value.code

    assert exit_code() == 3  # one entry passed triage and isn't read yet
    c = db.connect(path)
    eid = c.execute("SELECT id FROM entries").fetchone()[0]
    c.execute("INSERT INTO batches VALUES ('msgbatch_x', 'bizbash', '2026-01-01', 1, 0.1, 'open', NULL)")
    db.insert_classification(c, eid, basis="full_text", fetch_status="ok", image_url=None,
                             model="m", prompt_version=4, projects=[project("P")])
    c.commit()
    assert exit_code() == 3  # read, but a batch is still open
    c.execute("UPDATE batches SET status = 'collected'")
    c.commit()
    c.close()
    assert exit_code() == 0


def test_hand_picked_pages_are_triaged_and_fetched_first(conn, monkeypatch):
    backfill.store_found(conn, "bizbash", [
        sitemaps.Found("https://www.bizbash.com/event-tech/a", "2025-01-01", "BizBash", "sm"),
        sitemaps.Found("https://www.eventmarketer.com/article/grand-ex", None, "Event Marketer",
                       sitemaps.HAND_PICKED)])
    first = backfill.entries_needing_triage(conn, "bizbash", limit=1)
    assert first[0]["url"] == "https://www.eventmarketer.com/article/grand-ex"


def test_reset_redoes_old_prompt_results_but_not_open_batches(conn, monkeypatch):
    fake_fetch(monkeypatch)
    ids = backfill_entries(conn, 3)
    client, budget = FakeClient(), classify_budget(conn)
    backfill.submit(conn, "bizbash", client, budget, limit=2)
    client.messages.batches.finish("msgbatch_1")
    backfill.collect(conn, client, {"bizbash": budget})
    backfill.submit(conn, "bizbash", client, budget)          # third entry: batch still open
    # Pretend the first two were classified with the previous prompt.
    conn.execute("UPDATE articles SET prompt_version = prompt_version - 1")
    conn.commit()
    spent = budget.stage_spent()

    assert backfill.reset_old_results(conn, "bizbash") == 2
    assert conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 0
    assert [r[0] for r in conn.execute("SELECT entry_id FROM batch_items")] == [ids[2]]
    assert sorted(r["id"] for r in backfill.entries_to_submit(conn, "bizbash")) == ids[:2]
    assert conn.execute("SELECT COUNT(*) FROM triage").fetchone()[0] == 3
    assert budget.stage_spent() == spent                       # spend history kept
    assert backfill.reset_old_results(conn, "bizbash") == 0    # nothing left to reset
