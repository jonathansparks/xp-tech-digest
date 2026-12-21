"""Digest tests build a small database in a temp folder, so they never touch the real one."""

import re
from datetime import datetime, timezone

import pytest

from xpdigest import db
from xpdigest import rank
from xpdigest.digest import load, render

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
        triage="yes", source="Src", title=None, prompt_version=3):
    db.insert_entry(conn, {"url": url, "title": title or url, "summary": "s",
                           "published_at": published, "source": source, "feed_url": "f"})
    eid = conn.execute("SELECT id FROM entries WHERE url = ?", (url,)).fetchone()["id"]
    conn.execute("UPDATE entries SET first_seen_at = ? WHERE id = ?", (first_seen, eid))
    if triage:
        db.insert_triage(conn, eid, {"verdict": triage}, "m", 1)
    if projects is not None:
        db.insert_classification(conn, eid, basis=basis,
                                 fetch_status="ok" if basis == "full_text" else "http_error",
                                 image_url=None, model="m", prompt_version=prompt_version,
                                 projects=projects)
    conn.commit()
    return eid


def titles(items):
    return [p["title"] for p in items]


# ---------- ranking ----------

def test_v6_formula_doubles_novelty_and_integration(conn):
    # Old formula (N + I + P): both 11, craft breaks the tie for "balanced".
    # v6 (2N + 2I + C + P): "inventive" 22, "balanced" 20.
    add(conn, "https://a/1", [project("balanced", n=3, i=3, c=3, p=5)])
    add(conn, "https://a/2", [project("inventive", n=5, i=5, c=1, p=1)])
    assert titles(load(conn, SINCE, UNTIL)["top"]) == ["inventive", "balanced"]


def test_off_the_shelf_costs_three_points(conn):
    v6 = dict(modality=["photo booth"], entity_type="brand activation", source_detail="full",
              venue=None)
    add(conn, "https://a/1", [project("stock booth", n=3, i=3, c=3, p=4, off_the_shelf=True, **v6)],
        prompt_version=6)   # 6+6+3+4-3 = 16
    add(conn, "https://a/2", [project("bespoke", n=3, i=3, c=2, p=3, off_the_shelf=False, **v6)],
        prompt_version=6)   # 6+6+2+3 = 17
    top = load(conn, SINCE, UNTIL)["top"]
    assert titles(top) == ["bespoke", "stock booth"]
    page = render(load(conn, SINCE, UNTIL), SINCE, UNTIL, "2026-W50")
    assert "Off the shelf: <b>yes</b>" in page and "Modality: <b>photo booth</b>" in page


def test_missing_craft_takes_the_median_and_loses_ties(conn):
    # Median craft of all scored projects: [2, 4, 4] -> 4. "unknown" scores 6+6+4+3 = 19,
    # level with "craft4"; the tie goes to the real craft score.
    add(conn, "https://a/1", [project("craft2", c=2)])
    add(conn, "https://a/2", [project("craft4", c=4)])
    add(conn, "https://a/3", [project("unknown", c=None)])
    add(conn, "https://a/4", [project("other craft4", verdict="maybe", c=4)])
    assert rank.median_craft(conn) == 4
    assert titles(load(conn, SINCE, UNTIL)["top"]) == ["craft4", "unknown", "craft2"]


def test_full_tie_goes_to_newest_article(conn):
    add(conn, "https://a/old", [project("older")], published="2026-12-11T00:00:00+00:00")
    add(conn, "https://a/new", [project("newer")], published="2026-12-15T00:00:00+00:00")
    assert titles(load(conn, SINCE, UNTIL)["top"]) == ["newer", "older"]


def _v6(title, brand, venue, **kw):
    return project(title, brand=brand, venue=venue, modality=[], entity_type="brand activation",
                   off_the_shelf=False, source_detail="partial", **kw)


def test_related_entries_same_brand_and_venue_within_twelve_months(conn):
    add(conn, "https://a/now", [_v6("Humidity box", "göt2b (Henkel)", "Domino Park")],
        prompt_version=6, source="BizBash")
    # an older backfill entry 5 months earlier: linked, both kept
    old = add(conn, "https://a/earlier", [_v6("Dispenser", "göt2b", "domino park")],
              prompt_version=6, published="2026-07-01T00:00:00+00:00", source="Other")
    conn.execute("UPDATE entries SET origin = 'backfill' WHERE id = ?", (old,))
    add(conn, "https://a/too-old", [_v6("Old box", "göt2b", "Domino Park")], prompt_version=6,
        published="2025-06-01T00:00:00+00:00")
    add(conn, "https://a/elsewhere", [_v6("Other place", "göt2b", "Hudson Yards")],
        prompt_version=6, published="2026-12-01T00:00:00+00:00")
    conn.commit()
    card = load(conn, SINCE, UNTIL)["top"][0]
    assert [q["title"] for q in card["related"]] == ["Dispenser"]
    page = render(load(conn, SINCE, UNTIL), SINCE, UNTIL, "2026-W50")
    assert 'Related (same brand and venue): <a href="https://a/earlier">Dispenser (Other, Jul 2026)</a>' in page


def test_brand_matching_ignores_parentheses_and_splits_partners():
    assert rank._brands("göt2b (Henkel)") == {"göt2b"}
    assert rank._brands("Cash App; Square") == {"cashapp", "square"}


def test_verdicts_go_to_their_own_sections(conn):
    add(conn, "https://a/1", [project("Y", "yes"), project("M", "maybe"), project("N", "no")])
    data = load(conn, SINCE, UNTIL)
    assert titles(data["top"]) == ["Y"]
    assert titles(data["worth"]) == ["M"]
    assert data["leads"] == []


def test_rank_key_uses_craft_only_to_break_ties():
    d = datetime(2026, 12, 12, tzinfo=timezone.utc)
    low = {"novelty": 1, "integration": 1, "participation": 1, "craft": 5, "date": d}
    high = {"novelty": 2, "integration": 2, "participation": 1, "craft": None, "date": d}
    # low: 2+2+5+1 = 10; high: 4+4+3 (median)+1 = 12
    assert sorted([low, high], key=lambda p: rank.rank_key(p, 3.0)) == [high, low]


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
