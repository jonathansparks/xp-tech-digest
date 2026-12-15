from xpdigest import db


def _entry(url):
    return {"url": url, "title": "T", "summary": "S", "published_at": None,
            "source": "Test", "feed_url": "https://example.com/feed"}


def test_duplicate_url_is_ignored(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    assert db.insert_entry(conn, _entry("https://example.com/a")) is True
    assert db.insert_entry(conn, _entry("https://example.com/a")) is False
    assert db.insert_entry(conn, _entry("https://example.com/b")) is True
    assert conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0] == 2
