"""Stage 5: database export/restore, source health, ingest bookkeeping, robots safety,
Pages index, and a check that no secret is ever tracked by git."""

import re
import sqlite3
import subprocess
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from xpdigest import db, fetch, health, sync
from xpdigest.digest import write_index

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)


def entry(i, source="Test", seen=None):
    return {"url": f"https://example.com/{source}/{i}", "title": f"T{i} 'quoted'\nline two",
            "summary": "S", "published_at": None, "source": source,
            "feed_url": "https://example.com/feed"}


# ---------- export / restore ----------

def test_export_restore_round_trip_is_exact(tmp_path):
    conn = db.connect(tmp_path / "a.db")
    for i in range(5):
        db.insert_entry(conn, entry(i))
    db.insert_triage(conn, 1, {"verdict": "maybe", "reason": "émoji ✓ and 'quotes'"}, "m", 1)
    db.record_feed_check(conn, "Test", seen=5, new=5)
    conn.commit()
    conn.close()
    sync.export(tmp_path / "a.db", tmp_path / "a.sql")
    sync.restore(tmp_path / "a.sql", tmp_path / "b.db")
    sync.export(tmp_path / "b.db", tmp_path / "b.sql")
    assert (tmp_path / "a.sql").read_bytes() == (tmp_path / "b.sql").read_bytes()
    b = sqlite3.connect(tmp_path / "b.db")
    assert b.execute("SELECT reason FROM triage").fetchone()[0] == "émoji ✓ and 'quotes'"
    assert b.execute("SELECT title FROM entries WHERE id = 1").fetchone()[0] == "T0 'quoted'\nline two"


def test_export_refuses_to_replace_a_bigger_copy(tmp_path):
    conn = db.connect(tmp_path / "full.db")
    for i in range(3):
        db.insert_entry(conn, entry(i))
    conn.commit()
    conn.close()
    sync.export(tmp_path / "full.db", tmp_path / "saved.sql")
    db.connect(tmp_path / "empty.db").close()  # what a failed restore would leave
    with pytest.raises(sync.ShrinkRefused):
        sync.export(tmp_path / "empty.db", tmp_path / "saved.sql")
    assert (tmp_path / "saved.sql").read_text(encoding="utf-8").count('INSERT INTO "entries"') == 3


def test_bad_sql_leaves_existing_database_untouched(tmp_path):
    conn = db.connect(tmp_path / "keep.db")
    db.insert_entry(conn, entry(1))
    conn.commit()
    conn.close()
    with pytest.raises(sqlite3.Error):
        sync.restore_text("THIS IS NOT SQL;", tmp_path / "keep.db")
    assert sqlite3.connect(tmp_path / "keep.db").execute("SELECT COUNT(*) FROM entries").fetchone()[0] == 1


# ---------- health ----------

@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "h.db")


def _check(conn, source, when, error=None):
    conn.execute("INSERT INTO feed_checks (checked_at, source, status, error, seen, new) "
                 "VALUES (?, ?, ?, ?, ?, ?)",
                 (when.isoformat(), source, "failed" if error else "ok", error,
                  None if error else 10, None if error else 0))


def test_feed_failing_three_runs_in_a_row_is_flagged(conn):
    for d in range(3):
        _check(conn, "A", NOW - timedelta(days=d), error="HTTP 403")
    _check(conn, "B", NOW - timedelta(days=2), error="HTTP 403")
    _check(conn, "B", NOW - timedelta(days=1))
    _check(conn, "B", NOW, error="HTTP 403")
    flags = health.find_flags(conn, ["A", "B"], NOW)
    assert any("**A**: feed failed" in f for f in flags)
    assert not any("**B**" in f for f in flags)


def test_quiet_feed_flagged_only_after_watching_it_long_enough(conn):
    db.insert_entry(conn, entry(1, "Quiet"))
    conn.execute("UPDATE entries SET first_seen_at = ?", ((NOW - timedelta(days=20)).isoformat(),))
    _check(conn, "Quiet", NOW - timedelta(days=5))
    assert health.find_flags(conn, ["Quiet"], NOW) == []  # only 5 days of checks
    _check(conn, "Quiet", NOW - timedelta(days=15))
    assert any("no new entries in 14 days" in f for f in health.find_flags(conn, ["Quiet"], NOW))


def _article(conn, i, source, status, when):
    db.insert_entry(conn, entry(i, source))
    eid = conn.execute("SELECT id FROM entries WHERE url = ?",
                       (f"https://example.com/{source}/{i}",)).fetchone()[0]
    conn.execute("INSERT INTO articles VALUES (?, ?, ?, NULL, 'm', 4, ?)",
                 (eid, "full_text" if status == "ok" else "feed_summary", status, when.isoformat()))


def test_new_article_block_is_flagged_but_an_old_one_is_not(conn):
    for i, st in enumerate(["ok", "ok", "http_error", "http_error", "http_error"]):
        _article(conn, i, "NewlyBlocked", st, NOW - timedelta(days=5 - i))
    for i in range(4):  # blocked from the start, like Dezeen: nothing new to report
        _article(conn, 10 + i, "AlwaysBlocked", "http_error", NOW - timedelta(days=4 - i))
    flags = health.find_flags(conn, ["NewlyBlocked", "AlwaysBlocked"], NOW)
    assert any("**NewlyBlocked**: the last 3 article fetches failed" in f for f in flags)
    assert not any("AlwaysBlocked" in f for f in flags)


def test_set_aside_entry_is_flagged(conn):
    db.insert_entry(conn, entry(1))
    for _ in range(db.MAX_FAILURES):
        db.record_failure(conn, 1, "classify", "answer cut off at max_tokens")
    assert any("set aside" in f for f in health.find_flags(conn, [], NOW))


# ---------- ingest ----------

def test_ingest_records_each_feed_and_fails_only_when_all_fail(tmp_path, monkeypatch):
    from xpdigest import ingest

    feeds = tmp_path / "feeds.toml"
    feeds.write_text('[[feed]]\nname = "Good"\nurl = "https://good/feed"\n'
                     '[[feed]]\nname = "Bad"\nurl = "https://bad/feed"\n', encoding="utf-8")
    monkeypatch.setattr(ingest, "FEEDS_FILE", feeds)
    real_connect = db.connect
    monkeypatch.setattr(db, "connect", lambda *a, **k: real_connect(tmp_path / "i.db"))

    def fake_fetch(name, url):
        if name == "Bad":
            raise RuntimeError("HTTP 403")
        return [entry(1, name)]

    monkeypatch.setattr(ingest, "fetch_feed", fake_fetch)
    ingest.main()
    rows = real_connect(tmp_path / "i.db").execute(
        "SELECT source, status, error, seen, new FROM feed_checks ORDER BY source").fetchall()
    assert [tuple(r) for r in rows] == [("Bad", "failed", "RuntimeError: HTTP 403", None, None),
                                        ("Good", "ok", None, 1, 1)]

    monkeypatch.setattr(ingest, "fetch_feed", lambda name, url: (_ for _ in ()).throw(OSError("offline")))
    with pytest.raises(SystemExit):
        ingest.main()


# ---------- robots ----------

class _Resp:
    def __init__(self, body, ctype):
        self.body, self.headers = body, _Headers(ctype)

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Headers:
    def __init__(self, ctype):
        self.ctype = ctype

    def get_content_type(self):
        return self.ctype


@pytest.mark.parametrize("body, ctype, allowed", [
    (b"User-agent: *\nDisallow: /private/\n", "text/plain", True),
    (b"<!DOCTYPE html><html><title>Just a moment...</title></html>", "text/html", False),
    (b"<html>challenge</html>", "text/plain", False),
])
def test_bot_check_page_instead_of_robots_counts_as_disallow(monkeypatch, body, ctype, allowed):
    monkeypatch.setattr(fetch, "_robots_cache", {})
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: _Resp(body, ctype))
    rp = fetch._robots_for("https://site.example/a")
    assert rp.can_fetch(fetch.USER_AGENT, "https://site.example/article") is allowed


# ---------- Pages index ----------

def test_index_lists_weeks_newest_first(tmp_path):
    for week in ("2026-W50", "2026-W52", "2026-W51"):
        (tmp_path / f"{week}.html").write_text("x", encoding="utf-8")
    page = write_index(tmp_path).read_text(encoding="utf-8")
    assert re.findall(r'href="([^"]+)"', page) == ["archive.html", "2026-W52.html", "2026-W51.html", "2026-W50.html"]


# ---------- secrets ----------

KEY_PATTERN = re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}")


def test_no_env_file_or_api_key_is_tracked_by_git():
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True,
                             check=True).stdout.split()
    assert ".env" not in tracked
    assert not [f for f in tracked if f.endswith(".db") or f.endswith(".db.bak")]
    for f in tracked:
        path = ROOT / f
        if path.is_file():
            assert not KEY_PATTERN.search(path.read_text(encoding="utf-8", errors="replace")), f


def test_no_api_key_anywhere_in_git_history():
    history = subprocess.run(["git", "log", "--all", "-p"], cwd=ROOT, capture_output=True,
                             text=True, encoding="utf-8", errors="replace", check=True).stdout
    assert not KEY_PATTERN.search(history)
