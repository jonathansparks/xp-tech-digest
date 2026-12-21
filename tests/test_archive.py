"""Archive tests use a small temp database, like the digest tests."""

import json
import re
from datetime import datetime, timezone

from xpdigest import archive, rank
from xpdigest.digest import write_index
from tests.test_digest import add, conn, project  # noqa: F401  (conn is a fixture)


def page_data(page: str) -> list[dict]:
    m = re.search(r'<script type="application/json" id="data">(.*?)</script>', page, re.S)
    return json.loads(m.group(1))


def test_only_yes_and_maybe_read_in_full(conn):
    add(conn, "https://a/1", [project("full yes"), project("full maybe", verdict="maybe"),
                              project("full no", verdict="no")])
    add(conn, "https://a/2", [project("summary only")], basis="feed_summary")
    titles = {p["title"] for p in archive.load(conn)}
    assert titles == {"full yes", "full maybe"}


def test_backfill_entries_included(conn):
    eid = add(conn, "https://a/1", [project("old work")])
    conn.execute("UPDATE entries SET origin = 'backfill' WHERE id = ?", (eid,))
    assert [p["title"] for p in archive.load(conn)] == ["old work"]


def test_order_matches_rank_py(conn):
    add(conn, "https://a/1", [project("low", n=1, i=1)])
    add(conn, "https://a/2", [project("high", n=5, i=5)])
    add(conn, "https://a/3", [project("mid", n=3, i=3, c=None)])
    out = archive.load(conn)
    assert [p["title"] for p in out] == ["high", "mid", "low"]
    assert [p["rank"] for p in out] == [1, 2, 3]
    assert out[1]["score"] == rank.rank_score({"novelty": 3, "integration": 3, "craft": None,
                                               "participation": 3}, rank.median_craft(conn))


def test_year_fallback_is_flagged(conn):
    add(conn, "https://a/1", [project("stated", project_year=2025), project("unstated")])
    by = {p["title"]: p for p in archive.load(conn)}
    assert (by["stated"]["year"], by["stated"]["yearFallback"]) == (2025, False)
    assert (by["unstated"]["year"], by["unstated"]["yearFallback"]) == (2026, True)


def test_script_text_in_summary_cannot_escape(conn):
    evil = 'Nice. </script><img src=x onerror="alert(1)"> & more\u2028'
    add(conn, "https://a/1", [project("evil", summary=evil, build_notes="</SCRIPT>")])
    page = archive.render(archive.load(conn), datetime(2026, 12, 21, tzinfo=timezone.utc))
    data_block = page.split('id="data">', 1)[1].split("</script>", 1)[0]
    assert "<" not in data_block and ">" not in data_block
    assert page.count("</script>") == 2  # the data element and the code element, nothing else
    assert page_data(page)[0]["summary"] == evil


def test_bad_urls_are_dropped(conn):
    eid = add(conn, "javascript:alert(1)", [project("p")])
    conn.execute("UPDATE articles SET image_url = 'javascript:x' WHERE entry_id = ?", (eid,))
    p = archive.load(conn)[0]
    assert p["url"] is None and p["image"] is None


def test_index_links_archive(tmp_path):
    assert 'href="archive.html"' in write_index(tmp_path).read_text(encoding="utf-8")
