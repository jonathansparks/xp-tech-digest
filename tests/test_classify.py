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

YES = {"verdict": "yes", "experience_type": "Public Art", "technologies": ["Kinetic Flip-Dot Wall"],
       "brand": None, "agency": "Studio X", "fabricator": None, "location": "Miami, USA",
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
    from xpdigest.prompts import CLASSIFY_SYSTEM, TRIAGE_SYSTEM
    md = (Path(__file__).resolve().parent.parent / "CLAUDE.md").read_text(encoding="utf-8")
    assert CLASSIFY_SYSTEM in md and TRIAGE_SYSTEM in md
