"""Classify tests use a fake client and fake HTML, so they never call the API or the web."""

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from xpdigest import db
from xpdigest.classify import ClassifyFailed, Refused, classify_entry, validate_project
from xpdigest.fetch import og_image
from xpdigest.prompts import classify_user_message

ENTRY = {"id": 1, "source": "Test", "title": "Kinetic wall", "url": "https://example.com/a",
         "summary": "A wall that moves."}

YES = {"title": "Kinetic wall", "verdict": "yes", "experience_type": "Public Art", "technologies": ["Kinetic Flip-Dot Wall"],
       "brand": None, "agency": "Studio X", "fabricator": None, "location": "Miami, USA",
       "project_year": 2026,
       "novelty": 4, "integration": 5, "craft": None, "participation": 2,
       "build_notes": "flip-dots; Arduino", "summary": "One. Two."}


class FakeClient:
    def __init__(self, texts, stop_reason="end_turn", model="claude-sonnet-5-5"):
        content = [SimpleNamespace(type="thinking", thinking="")]
        content += [SimpleNamespace(type="text", text=t) for t in texts]
        message = SimpleNamespace(stop_reason=stop_reason, content=content, model=model, usage=None,
                                  stop_details=SimpleNamespace(category="cyber"))
        self.kwargs = None

        @contextmanager
        def stream(**kwargs):
            self.kwargs = kwargs
            yield SimpleNamespace(get_final_message=lambda: message)

        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=stream))


def test_roundup_returns_every_project_and_sends_api_settings():
    client = FakeClient([json.dumps({"projects": [YES, {**YES, "verdict": "maybe"}]})])
    projects, model, _ = classify_entry(client, ENTRY, "full text")
    assert [p["verdict"] for p in projects] == ["yes", "maybe"]
    assert projects[0]["experience_type"] == "public art"
    assert projects[0]["technologies"] == ["kinetic flip-dot wall"]
    assert client.kwargs["output_config"]["effort"] == "low"
    assert client.kwargs["fallbacks"] == "default"
    assert client.kwargs["betas"] == ["server-side-fallback-2026-07-01"]


def test_text_split_by_mid_stream_fallback_is_joined():
    answer = json.dumps({"projects": [YES]})
    client = FakeClient([answer[:20], answer[20:]], model="claude-sonnet-5")
    projects, model, _ = classify_entry(client, ENTRY, None)
    assert len(projects) == 1 and model == "claude-sonnet-5"


def test_refusal_after_whole_chain_raises():
    with pytest.raises(Refused):
        classify_entry(FakeClient([], stop_reason="refusal"), ENTRY, None)


@pytest.mark.parametrize("bad", [{"novelty": 6}, {"craft": 0}, {"verdict": "probably"},
                                 {"experience_type": "concert"}, {"summary": " "}])
def test_out_of_range_or_unknown_values_are_rejected(bad):
    with pytest.raises(ClassifyFailed):
        validate_project({**YES, **bad})


def test_no_verdict_clears_scores_and_tags():
    p = validate_project({**YES, "verdict": "no"})
    assert p["technologies"] == [] and p["novelty"] is None and p["experience_type"] is None
    assert p["summary"] == "One. Two."


def test_article_text_tag_left_out_when_fetch_failed():
    assert "<article_text>" not in classify_user_message(ENTRY, None)
    assert "<article_text>a &lt;b&gt;</article_text>" in classify_user_message(ENTRY, "a <b>")


def test_og_image_made_absolute():
    html = '<html><head><meta property="og:image" content="/img/x.jpg"></head></html>'
    assert og_image(html, "https://example.com/post/1") == "https://example.com/img/x.jpg"
    assert og_image("<html></html>", "https://example.com/") is None


def test_insert_classification_stores_one_row_per_project(tmp_path):
    conn = db.connect(tmp_path / "test.db")
    db.insert_entry(conn, {"url": "https://example.com/a", "title": "T", "summary": "S",
                           "published_at": None, "source": "Test", "feed_url": "f"})
    db.insert_triage(conn, 1, {"verdict": "maybe", "reason": "r"}, "m", 1)
    assert len(db.entries_needing_classification(conn)) == 1
    projects = [validate_project(YES), validate_project({**YES, "verdict": "maybe"})]
    db.insert_classification(conn, 1, basis="full_text", fetch_status="ok", image_url=None,
                             model="m", prompt_version=1, projects=projects)
    rows = conn.execute("SELECT position, technologies FROM projects ORDER BY position").fetchall()
    assert [r["position"] for r in rows] == [0, 1]
    assert json.loads(rows[0]["technologies"]) == ["kinetic flip-dot wall"]
    assert db.entries_needing_classification(conn) == []


def test_prompt_in_code_matches_claude_md():
    from pathlib import Path
    from xpdigest.prompts import CLASSIFY_SYSTEM, RESCORE_SYSTEM, TRIAGE_SYSTEM
    md = (Path(__file__).resolve().parent.parent / "CLAUDE.md").read_text(encoding="utf-8")
    assert CLASSIFY_SYSTEM in md and TRIAGE_SYSTEM in md and RESCORE_SYSTEM in md


def _seed_classified(tmp_path, prompt_version, n_projects=2):
    conn = db.connect(tmp_path / "test.db")
    db.insert_entry(conn, {"url": "https://example.com/a", "title": "T", "summary": "S",
                           "published_at": None, "source": "Test", "feed_url": "f"})
    db.insert_triage(conn, 1, {"verdict": "yes", "reason": "r"}, "m", 1)
    db.insert_classification(conn, 1, basis="full_text", fetch_status="ok", image_url=None,
                             model="old", prompt_version=prompt_version,
                             projects=[validate_project(YES)] * n_projects)
    conn.commit()
    return conn


def test_older_prompt_version_selected_only_with_reclassify(tmp_path):
    conn = _seed_classified(tmp_path, prompt_version=1)
    assert db.entries_needing_classification(conn) == []
    assert len(db.entries_needing_classification(conn, reclassify_below=2)) == 1
    assert db.entries_needing_classification(conn, reclassify_below=1) == []


def test_reclassify_replaces_projects_and_updates_article(tmp_path):
    conn = _seed_classified(tmp_path, prompt_version=1, n_projects=2)
    db.insert_classification(conn, 1, basis="feed_summary", fetch_status="no_text",
                             image_url=None, model="new", prompt_version=2,
                             projects=[validate_project({**YES, "verdict": "maybe"})])
    conn.commit()
    articles = conn.execute("SELECT * FROM articles").fetchall()
    assert len(articles) == 1
    assert (articles[0]["prompt_version"], articles[0]["model"], articles[0]["basis"]) == (
        2, "new", "feed_summary")
    assert [r["verdict"] for r in conn.execute("SELECT verdict FROM projects")] == ["maybe"]


def test_failed_reclassify_rolls_back_and_keeps_old_result(tmp_path):
    conn = _seed_classified(tmp_path, prompt_version=1, n_projects=2)
    bad = {**validate_project(YES), "verdict": "bogus"}  # violates the CHECK constraint
    with pytest.raises(Exception):
        db.insert_classification(conn, 1, basis="full_text", fetch_status="ok", image_url=None,
                                 model="new", prompt_version=2,
                                 projects=[validate_project(YES), bad])
    conn.commit()
    assert conn.execute("SELECT prompt_version FROM articles").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 2


def test_reclassify_flag_end_to_end(tmp_path, monkeypatch, capsys):
    import sys
    from xpdigest import classify
    from xpdigest.fetch import ArticleFetch

    _seed_classified(tmp_path, prompt_version=1, n_projects=2).close()
    real_connect = db.connect
    monkeypatch.setattr(db, "connect", lambda *a, **k: real_connect(tmp_path / "test.db"))
    monkeypatch.setattr(classify, "fetch_article", lambda url: ArticleFetch("no_text", None, None))
    client = FakeClient([json.dumps({"projects": [{**YES, "verdict": "maybe"}]})])
    monkeypatch.setattr(classify, "make_client", lambda: client)

    monkeypatch.setattr(sys, "argv", ["classify"])
    classify.main()
    assert "Nothing to classify" in capsys.readouterr().out
    assert client.kwargs is None  # no API call without the flag

    monkeypatch.setattr(sys, "argv", ["classify", "--reclassify"])
    classify.main()
    conn = real_connect(tmp_path / "test.db")
    assert conn.execute("SELECT prompt_version FROM articles").fetchone()[0] == classify.CLASSIFY_PROMPT_VERSION
    assert [r[0] for r in conn.execute("SELECT verdict FROM projects")] == ["maybe"]


def test_title_is_required_and_stored(tmp_path):
    with pytest.raises(ClassifyFailed):
        validate_project({**YES, "title": " "})
    conn = _seed_classified(tmp_path, prompt_version=3, n_projects=1)
    assert conn.execute("SELECT title FROM projects").fetchone()[0] == "Kinetic wall"


def test_existing_database_gets_title_column(tmp_path):
    import sqlite3
    old = sqlite3.connect(tmp_path / "old.db")
    old.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, entry_id INTEGER, summary TEXT)")
    old.commit()
    old.close()
    conn = db.connect(tmp_path / "old.db")
    assert "title" in {r["name"] for r in conn.execute("PRAGMA table_info(projects)")}


def _fake_urlopen(outcomes, calls):
    import urllib.error

    class Resp:
        headers = SimpleNamespace(get_content_charset=lambda: "utf-8")
        def read(self): return ("<html><body><article><p>" + "Kinetic wall text. " * 30
                                + "</p></article></body></html>").encode()
        def geturl(self): return "https://example.com/a"
        def __enter__(self): return self
        def __exit__(self, *e): return False

    def urlopen(req, timeout=None):
        calls.append(timeout)
        outcome = outcomes.pop(0)
        if outcome == "ok":
            return Resp()
        if isinstance(outcome, int):
            raise urllib.error.HTTPError("https://example.com/a", outcome, "x", {}, None)
        raise TimeoutError("read timed out")
    return urlopen


@pytest.mark.parametrize("outcomes,status,n_calls", [
    (["timeout", "ok"], "ok", 2),            # retried once, then fine
    (["timeout", "timeout"], "http_error", 2),  # only one retry
    ([503, "ok"], "ok", 2),                  # server error is retried
    ([403], "http_error", 1),                # bot block is not retried
])
def test_article_fetch_timeout_and_retry(monkeypatch, outcomes, status, n_calls):
    import urllib.request
    import urllib.robotparser
    from xpdigest import fetch

    allow = urllib.robotparser.RobotFileParser()
    allow.allow_all = True
    monkeypatch.setattr(fetch, "_robots_for", lambda url: allow)
    monkeypatch.setattr(fetch, "RETRY_PAUSE", 0)
    calls = []
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen(list(outcomes), calls))
    assert fetch.fetch_article("https://example.com/a").status == status
    assert calls == [60] * n_calls


@pytest.mark.parametrize("year", [1850, 2200, "2025", True, 2025.0])
def test_bad_project_year_is_rejected(year):
    with pytest.raises(ClassifyFailed):
        validate_project({**YES, "project_year": year})


def test_project_year_kept_on_no_verdict_and_stored(tmp_path):
    assert validate_project({**YES, "verdict": "no"})["project_year"] == 2026
    assert validate_project({**YES, "project_year": None})["project_year"] is None
    conn = _seed_classified(tmp_path, prompt_version=4, n_projects=1)
    assert conn.execute("SELECT project_year FROM projects").fetchone()[0] == 2026


def test_existing_database_gets_project_year_column(tmp_path):
    import sqlite3
    old = sqlite3.connect(tmp_path / "old.db")
    old.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, entry_id INTEGER, title TEXT,"
                " summary TEXT)")
    old.commit()
    old.close()
    conn = db.connect(tmp_path / "old.db")
    assert "project_year" in {r["name"] for r in conn.execute("PRAGMA table_info(projects)")}


def test_publication_date_sent_falls_back_to_first_seen():
    published = classify_user_message({**ENTRY, "published_at": "2026-12-03T18:07:58+00:00",
                                       "first_seen_at": "2026-12-05T00:00:00+00:00"}, None)
    assert "<published>2026-12-03</published>" in published
    seen = classify_user_message({**ENTRY, "published_at": None,
                                  "first_seen_at": "2026-12-05T00:00:00+00:00"}, None)
    assert "<published>2026-12-05</published>" in seen


# ---------- prompt v6 ----------

V6 = {"modality": ["Kinetic", "sensing/CV", "kinetic"], "entity_type": "Art", "off_the_shelf": False,
      "source_detail": "full", "venue": " Domino Park "}


def test_v6_fields_validated_and_stored(tmp_path):
    p = validate_project({**YES, **V6})
    assert p["modality"] == ["kinetic", "sensing/CV"] and p["entity_type"] == "art"
    assert p["venue"] == "Domino Park" and p["off_the_shelf"] is False
    conn = db.connect(tmp_path / "t.db")
    db.insert_entry(conn, {"url": "https://e/1", "title": "T", "summary": "S", "published_at": None,
                           "source": "Test", "feed_url": "f"})
    db.insert_classification(conn, 1, basis="full_text", fetch_status="ok", image_url=None,
                             model="m", prompt_version=6, projects=[p])
    row = conn.execute("SELECT modality, entity_type, off_the_shelf, source_detail, venue, "
                       "score_basis, score_version FROM projects").fetchone()
    assert tuple(row) == ('["kinetic", "sensing/CV"]', "art", 0, "full", "Domino Park",
                          "full_text", 6)


@pytest.mark.parametrize("bad", [{"modality": ["laser"]}, {"entity_type": "museum"},
                                 {"off_the_shelf": "yes"}, {"source_detail": "rich"},
                                 {"modality": "kinetic"}])
def test_bad_v6_values_are_rejected(bad):
    with pytest.raises(ClassifyFailed):
        validate_project({**YES, **V6, **bad})


def test_no_verdict_clears_v6_tags_but_keeps_venue():
    p = validate_project({**YES, **V6, "verdict": "no"})
    assert p["modality"] == [] and p["entity_type"] is None and p["off_the_shelf"] is None
    assert p["source_detail"] is None and p["venue"] == "Domino Park"


@pytest.mark.parametrize("field,value", [("summary", 'Nice. {"title": "x"}'),
                                         ("build_notes", 'servos; "verdict": "yes"'),
                                         ("technologies", ['{"verdict"'])])
def test_json_fragment_in_a_text_field_is_rejected(field, value):
    from xpdigest.classify import BadText
    with pytest.raises(BadText):
        validate_project({**YES, **V6, field: value})


class SequenceClient:
    """Answers each streamed call with the next text in turn."""
    def __init__(self, texts):
        self.texts, self.calls = list(texts), 0
        outer = self

        @contextmanager
        def stream(**kwargs):
            text = outer.texts[outer.calls]
            outer.calls += 1
            msg = SimpleNamespace(stop_reason="end_turn", model="claude-sonnet-5-5", usage=None,
                                  content=[SimpleNamespace(type="text", text=text)], stop_details=None)
            yield SimpleNamespace(get_final_message=lambda: msg)
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=stream))


def test_json_fragment_is_retried_once_then_fails():
    from xpdigest.classify import BadText
    bad = json.dumps({"projects": [{**YES, **V6, "summary": 'One. {"verdict": "yes"'}]})
    good = json.dumps({"projects": [{**YES, **V6}]})
    client = SequenceClient([bad, good])
    projects, _, _ = classify_entry(client, ENTRY, "text")
    assert client.calls == 2 and projects[0]["summary"] == "One. Two."
    client = SequenceClient([bad, bad])
    with pytest.raises(BadText):
        classify_entry(client, ENTRY, "text")
    assert client.calls == 2
    client = SequenceClient([bad, good])
    with pytest.raises(BadText):
        classify_entry(client, ENTRY, "text", retry_bad_text=False)
    assert client.calls == 1
