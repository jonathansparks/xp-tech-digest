"""Digest tests build a small database in a temp folder, so they never touch the real one."""

import re
from datetime import datetime, timezone

import pytest

from xpdigest import db
from xpdigest.digest import load, rank_key, render

SINCE = datetime(2026, 12, 10, tzinfo=timezone.utc)
UNTIL = datetime(2026, 12, 17, tzinfo=timezone.utc)
IN_WINDOW = "2026-12-12T10:00:00+00:00"


def project(title, verdict="yes", n=3, i=3, c=3, p=3, **extra):
    scored = verdict != "no"
    return {"title": title, "verdict": verdict, "experience_type": "pop-up" if scored else None,
            "technologies": ["projection mapping"] if scored else [], "brand": None,
            "agency": None, "fabricator": None, "location": None, "project_year": None,
            "novelty": n if scored else None, "integration": i if scored else None,
            "craft": c if scored else None, "participation": p if scored else None,
            "build_notes": None, "summary": f"{title} summary. Second sentence.", **extra}


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "test.db")


def add(conn, url, projects, basis="full_text", published=IN_WINDOW, first_seen=IN_WINDOW,
        triage="yes", source="Src", title=None):
    db.insert_entry(conn, {"url": url, "title": title or url, "summary": "s",
                           "published_at": published, "source": source, "feed_url": "f"})
    eid = conn.execute("SELECT id FROM entries WHERE url = ?", (url,)).fetchone()["id"]
    conn.execute("UPDATE entries SET first_seen_at = ? WHERE id = ?", (first_seen, eid))
    if triage:
        db.insert_triage(conn, eid, {"verdict": triage}, "m", 1)
    if projects is not None:
        db.insert_classification(conn, eid, basis=basis,
                                 fetch_status="ok" if basis == "full_text" else "http_error",
                                 image_url=None, model="m", prompt_version=3, projects=projects)
    conn.commit()
    return eid


def titles(items):
    return [p["title"] for p in items]


# ---------- ranking ----------

def test_ranking_sum_first_then_craft_with_missing_craft_lowest(conn):
    add(conn, "https://a/1", [project("sum15 craft-none", n=5, i=5, p=5, c=None)])
    add(conn, "https://a/2", [project("sum14 craft5", n=5, i=4, p=5, c=5)])
    add(conn, "https://a/3", [project("sum14 craft-none", n=5, i=5, p=4, c=None)])
    add(conn, "https://a/4", [project("sum14 craft1", n=4, i=5, p=5, c=1)])
    top = load(conn, SINCE, UNTIL)["top"]
    assert titles(top) == ["sum15 craft-none", "sum14 craft5", "sum14 craft1", "sum14 craft-none"]


def test_full_tie_goes_to_newest_article(conn):
    add(conn, "https://a/old", [project("older")], published="2026-12-11T00:00:00+00:00")
    add(conn, "https://a/new", [project("newer")], published="2026-12-15T00:00:00+00:00")
    assert titles(load(conn, SINCE, UNTIL)["top"]) == ["newer", "older"]


def test_verdicts_go_to_their_own_sections(conn):
    add(conn, "https://a/1", [project("Y", "yes"), project("M", "maybe"), project("N", "no")])
    data = load(conn, SINCE, UNTIL)
    assert titles(data["top"]) == ["Y"]
    assert titles(data["worth"]) == ["M"]
    assert data["leads"] == []


def test_rank_key_ignores_craft_when_sums_differ():
    d = datetime(2026, 12, 12, tzinfo=timezone.utc)
    low = {"novelty": 1, "integration": 1, "participation": 1, "craft": 5, "date": d}
    high = {"novelty": 2, "integration": 1, "participation": 1, "craft": None, "date": d}
    assert sorted([low, high], key=rank_key) == [high, low]


# ---------- leads rule ----------

def test_summary_only_entries_are_leads_never_scored_projects(conn):
    add(conn, "https://lead/yes", [project("Lead yes", "yes", n=5, i=5, p=5)],
        basis="feed_summary", title="Lead yes article")
    add(conn, "https://lead/maybe", [project("Lead maybe", "maybe")],
        basis="feed_summary", title="Lead maybe article")
    data = load(conn, SINCE, UNTIL)
    assert data["top"] == [] and data["worth"] == []
    assert sorted(e["title"] for e in data["leads"]) == ["Lead maybe article", "Lead yes article"]

    page = render(data, SINCE, UNTIL, "2026-W51")
    leads_html = page.split('id="leads"')[1].split('id="health"')[0]
    assert "Lead yes article" in leads_html
    assert "Novelty" not in leads_html and "Lead yes summary" not in leads_html
    assert "Lead yes" not in page.split('id="leads"')[0]  # not shown as a project card


def test_summary_only_entry_with_only_no_projects_is_not_a_lead(conn):
    add(conn, "https://lead/no", [project("Nope", "no")], basis="feed_summary")
    assert load(conn, SINCE, UNTIL)["leads"] == []


def test_roundup_lead_listed_once(conn):
    add(conn, "https://lead/roundup", [project("A"), project("B", "maybe")], basis="feed_summary")
    assert len(load(conn, SINCE, UNTIL)["leads"]) == 1


# ---------- empty sections ----------

def test_empty_database_gives_all_sections_with_placeholder(conn):
    data = load(conn, SINCE, UNTIL)
    page = render(data, SINCE, UNTIL, "2026-W51")
    for heading in ("Top projects", "Worth a look", "Leads", "Source health"):
        assert f">{heading}</h2>" in page
    assert page.count("Nothing this week.") == 4
    assert page.startswith("<!DOCTYPE html>") and page.rstrip().endswith("</html>")


def test_one_empty_section_among_full_ones(conn):
    add(conn, "https://a/1", [project("Only yes")])
    page = render(load(conn, SINCE, UNTIL), SINCE, UNTIL, "2026-W51")
    assert page.count("Nothing this week.") == 2  # worth a look and leads


# ---------- window ----------

def test_window_uses_published_then_first_seen(conn):
    add(conn, "https://w/before", [project("before")], published="2026-12-09T23:59:59+00:00")
    add(conn, "https://w/start", [project("at start")], published="2026-12-10T00:00:00+00:00")
    add(conn, "https://w/nopub", [project("no published_at")], published=None,
        first_seen="2026-12-12T00:00:00+00:00")
    add(conn, "https://w/offset", [project("offset")], published="2026-12-10T01:00:00+02:00")
    assert sorted(titles(load(conn, SINCE, UNTIL)["top"])) == ["at start", "no published_at"]


# ---------- source health ----------

def test_source_health_counts(conn):
    add(conn, "https://h/1", [project("Y"), project("M", "maybe")], source="S")
    add(conn, "https://h/2", [project("M2", "maybe")], source="S", triage="maybe")
    add(conn, "https://h/3", None, source="S", triage="no")
    add(conn, "https://h/4", None, source="S", triage=None)
    assert load(conn, SINCE, UNTIL)["health"] == {"S": {"ingested": 4, "passed": 2, "yes": 1}}


def test_disabled_source_is_marked(conn):
    add(conn, "https://h/1", [project("Y")], source="Old feed")
    page = render(load(conn, SINCE, UNTIL), SINCE, UNTIL, "W", disabled={"Old feed"})
    assert "Old feed <span class=\"meta\">(disabled)</span>" in page


# ---------- escaping ----------

def test_text_is_escaped_and_bad_links_dropped(conn):
    add(conn, "javascript:alert(1)", [project("<script>alert(1)</script>", agency="A & B")])
    page = render(load(conn, SINCE, UNTIL), SINCE, UNTIL, "W")
    assert "<script>" not in page
    assert "&lt;script&gt;" in page and "A &amp; B" in page
    assert not re.search(r'href="javascript', page, re.I)


# ---------- per-article cap ----------

def test_roundup_capped_at_three_cards_rest_folded_into_first(conn):
    add(conn, "https://x/roundup", [project(f"R{k}", n=5 - k % 3) for k in range(6)])
    add(conn, "https://x/single", [project("Solo", n=1)])
    data = load(conn, SINCE, UNTIL)
    from collections import Counter
    assert max(Counter(p["entry_id"] for p in data["top"]).values()) <= 3
    assert len(data["top"]) == 4  # 3 from the roundup + Solo
    first = data["top"][0]
    assert first["title"] in ("R0", "R3") and len(first["more"]) == 3
    page = render(data, SINCE, UNTIL, "2026-W51")
    assert "+3 more from this article" in page
    assert "7 top projects" in page  # header counts folded projects too


def test_year_shown_on_card(conn):
    add(conn, "https://x/a", [project("Dated", project_year=2025)])
    assert "Year: <b>2025</b>" in render(load(conn, SINCE, UNTIL), SINCE, UNTIL, "w")
