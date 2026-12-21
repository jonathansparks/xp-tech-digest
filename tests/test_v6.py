"""Prompt v6 passes (xpdigest.v6) with a fake Message Batches client: no API or web calls."""

import json
from types import SimpleNamespace

import pytest

from xpdigest import db, v6
from xpdigest.fetch import ArticleFetch
from xpdigest.prompts import RESCORE_SYSTEM, SCORING_RULES, CLASSIFY_SYSTEM

from test_backfill import FakeClient, message, succeeded  # noqa: E402

V6_TAGS = {"modality": ["sensing/CV"], "entity_type": "brand activation", "off_the_shelf": False,
           "source_detail": "full", "venue": "Domino Park"}


def project(title, verdict="yes", n=3, i=3, c=3, p=3):
    return {"title": title, "verdict": verdict, "experience_type": "pop-up",
            "technologies": ["humidity sensor"], "brand": "göt2b", "agency": None,
            "fabricator": None, "location": None, "project_year": None, "novelty": n,
            "integration": i, "craft": c, "participation": p, "build_notes": None,
            "summary": f"{title}. Second sentence."}


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("XPD_BACKFILL_CAP_V6", "5")
    c = db.connect(tmp_path / "t.db")
    v6.ensure_tables(c)
    return c


def add_entry(conn, url, projects, prompt_version=5):
    db.insert_entry(conn, {"url": url, "title": url, "summary": "s", "published_at": "2026-06-01",
                           "source": "BizBash", "feed_url": "f"})
    eid = conn.execute("SELECT id FROM entries WHERE url = ?", (url,)).fetchone()[0]
    db.insert_triage(conn, eid, {"verdict": "yes"}, "m", 1)
    db.insert_classification(conn, eid, basis="full_text", fetch_status="ok", image_url="https://img/old",
                             model="m", prompt_version=prompt_version, projects=projects)
    conn.commit()
    return eid


def rescore_answer(params, change=None):
    """A rescore answer for every project id in a request's user message."""
    msg = params["messages"][0]["content"]
    ids = [int(x.split('"')[0]) for x in msg.split('<project id="')[1:]]
    out = []
    for pid in ids:
        r = {"id": pid, "novelty": 4, "integration": 5, "craft": None, "participation": 2, **V6_TAGS}
        if change:
            r.update(change(pid))
        out.append(r)
    return json.dumps({"projects": out})


def test_rules_are_shared_by_both_prompts():
    assert SCORING_RULES in CLASSIFY_SYSTEM and SCORING_RULES in RESCORE_SYSTEM
    assert "Xenomorph" in SCORING_RULES and "never above 3" in SCORING_RULES


def test_rescore_updates_scores_in_place_and_keeps_rows(conn):
    e1 = add_entry(conn, "https://a/1", [project("A"), project("B"), project("C", verdict="no")])
    before = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM projects")}
    client = FakeClient()
    counts = v6.submit_rescore(conn, client, v6.budget_for(conn, "t"))
    assert counts["projects"] == 2  # the no row is not rescored
    sent = client.messages.batches.sent[0]
    assert len(sent) == 1 and sent[0]["params"]["system"] == RESCORE_SYSTEM
    assert "<summary>A. Second sentence.</summary>" in sent[0]["params"]["messages"][0]["content"]
    client.messages.batches.finish("msgbatch_1", lambda cid: succeeded(
        message(rescore_answer(sent[0]["params"]))))
    assert v6.collect(conn, client)["rescored"] == 2

    after = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM projects")}
    assert set(after) == set(before)  # same rows, same ids
    a = next(r for r in after.values() if r["title"] == "A")
    assert (a["novelty"], a["integration"], a["craft"], a["participation"]) == (4, 5, None, 2)
    assert a["score_basis"] == "stored_fields" and a["score_version"] == 6
    assert a["venue"] == "Domino Park" and json.loads(a["modality"]) == ["sensing/CV"]
    assert a["summary"] == before[a["id"]]["summary"]  # text fields untouched
    assert client.messages.batches.deleted == ["msgbatch_1"]
    # spent in the backfill pool under stage v6
    assert conn.execute("SELECT pool, stage FROM api_spend").fetchall()[0][:] == ("backfill", "v6")
    # nothing left to rescore
    assert v6.projects_to_rescore(conn) == []


def test_rescore_chunks_never_split_an_entry():
    rows = [{"id": i, "entry_id": i // 15} for i in range(45)]  # 3 entries of 15
    groups = v6.chunks(rows)
    assert [len(g) for g in groups] == [15, 15, 15]
    for g in groups:
        assert len({r["entry_id"] for r in g}) == 1


def test_bad_or_missing_rescore_results_retry_once_then_stop(conn):
    add_entry(conn, "https://a/1", [project("A"), project("B")])
    client = FakeClient()
    budget = v6.budget_for(conn, "t")
    v6.submit_rescore(conn, client, budget)
    ids = [r[0] for r in conn.execute("SELECT id FROM projects ORDER BY id")]
    # A gets a JSON fragment in its venue, B is left out of the answer
    params = client.messages.batches.sent[0][0]["params"]
    answer = json.loads(rescore_answer(params, lambda pid: {"venue": '{"verdict": "yes"'}
                                       if pid == ids[0] else {}))
    answer["projects"] = [p for p in answer["projects"] if p["id"] == ids[0]]
    client.messages.batches.finish("msgbatch_1", lambda cid: succeeded(message(json.dumps(answer))))
    counts = v6.collect(conn, client)
    assert counts == {"invalid, requeue": 1, "missing, requeue": 1, "batches collected": 1}
    # second attempt: both fail again, then they are given up on
    v6.submit_rescore(conn, client, budget)
    client.messages.batches.finish("msgbatch_2", lambda cid: succeeded(message(text=None, stop="max_tokens")))
    assert v6.collect(conn, client)["max_tokens, failed"] == 2
    assert v6.projects_to_rescore(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM projects WHERE score_version IS NOT NULL").fetchone()[0] == 0


def test_rescore_stops_at_the_cap_before_sending(conn, monkeypatch):
    monkeypatch.setenv("XPD_BACKFILL_CAP_V6", "0.001")
    add_entry(conn, "https://a/1", [project("A")])
    client = FakeClient()
    counts = v6.submit_rescore(conn, client, v6.budget_for(conn, "t"))
    assert counts == {"stopped at limit": 1} and client.messages.batches.sent == []


def test_v6_stage_cap_is_within_the_five_dollar_total(tmp_path, monkeypatch):
    from xpdigest import budget
    monkeypatch.delenv("XPD_BACKFILL_CAP_V6", raising=False)
    c = db.connect(tmp_path / "t.db")
    if "v6" in budget.STAGE_CAP_DEFAULTS:
        assert budget.STAGE_CAP_DEFAULTS["v6"] <= 5.00  # the owner's $5 for all of v6
        assert v6.budget_for(c, "t").cap == budget.STAGE_CAP_DEFAULTS["v6"]
    else:
        with pytest.raises(SystemExit):
            v6.budget_for(c, "t")


def full_answer(title="New v6 project"):
    p = {**project(title, n=5, i=5, c=4, p=4), **V6_TAGS}
    return json.dumps({"projects": [p]})


def test_full_pass_replaces_projects_and_keeps_old_on_fetch_failure(conn, monkeypatch):
    good = add_entry(conn, "https://a/good", [project("Old good")])
    blocked = add_entry(conn, "https://a/blocked", [project("Old blocked")])
    marker = "ARTICLE-TEXT-MARKER " * 50
    monkeypatch.setattr(v6, "fetch_article", lambda url: ArticleFetch(
        "ok", marker, None, None) if url.endswith("good") else ArticleFetch("http_error", None, None, None))
    v6.plan_full(conn, [good, blocked])
    client = FakeClient()
    counts = v6.submit_full(conn, client, v6.budget_for(conn, "t"))
    assert counts["submitted"] == 1 and counts["fetch http_error"] == 1
    client.messages.batches.finish("msgbatch_1", lambda cid: succeeded(message(full_answer())))
    assert v6.collect(conn, client)["classified"] == 1

    titles = dict(conn.execute("SELECT entry_id, title FROM projects").fetchall())
    assert titles == {good: "New v6 project", blocked: "Old blocked"}
    row = conn.execute("SELECT * FROM projects WHERE entry_id = ?", (good,)).fetchone()
    assert row["score_basis"] == "full_text" and row["entity_type"] == "brand activation"
    art = conn.execute("SELECT prompt_version, image_url FROM articles WHERE entry_id = ?", (good,)).fetchone()
    assert tuple(art) == (6, "https://img/old")  # no new og:image: the old one is kept
    # the article text is not stored anywhere in the database
    dump = "\n".join(conn.iterdump())
    assert "ARTICLE-TEXT-MARKER" not in dump


def test_full_pass_json_in_text_goes_to_one_sync_retry(conn, monkeypatch):
    eid = add_entry(conn, "https://a/1", [project("Old")])
    monkeypatch.setattr(v6, "fetch_article", lambda url: ArticleFetch("ok", "text " * 400, None, None))
    calls = []

    def classify_entry(client, entry, text, budget=None, max_tokens=None, retry_bad_text=True):
        calls.append((max_tokens, retry_bad_text))
        from xpdigest.classify import validate_project
        return [validate_project({**project("Retried"), **V6_TAGS})], "claude-sonnet-5-5", None
    monkeypatch.setattr(v6, "classify_entry", classify_entry)
    v6.plan_full(conn, [eid])
    client = FakeClient()
    v6.submit_full(conn, client, v6.budget_for(conn, "t"))
    bad = json.dumps({"projects": [{**project("X"), **V6_TAGS, "summary": 'S. {"title": 1'}]})
    client.messages.batches.finish("msgbatch_1", lambda cid: succeeded(message(bad)))
    assert v6.collect(conn, client) == {"BadText, retry queued": 1, "batches collected": 1,
                                        "BadText, retried": 1}
    assert calls == [(16000, False)]
    assert conn.execute("SELECT title FROM projects").fetchone()[0] == "Retried"


def test_select_full_takes_top_projects_and_thin_ones_lower_down(conn):
    # 3 entries; with top_n=1 and thin_top_n=2: the best entry, plus a thin one ranked second
    best = add_entry(conn, "https://a/best", [project("Best")])
    thin = add_entry(conn, "https://a/thin", [project("Thin")])
    low = add_entry(conn, "https://a/low", [project("Low")])
    scores = {best: (5, 5, 5, 5, "full"), thin: (4, 4, 4, 4, "thin"), low: (1, 1, 1, 1, "thin")}
    for eid, (n, i, c, p, detail) in scores.items():
        conn.execute("UPDATE projects SET novelty=?, integration=?, craft=?, participation=?, "
                     "source_detail=?, score_version=6, score_basis='stored_fields' "
                     "WHERE entry_id=?", (n, i, c, p, detail, eid))
    assert v6.select_full(conn, top_n=1, thin_top_n=2) == [best, thin]


def test_sync_retry_runs_after_the_batch_reservation_is_released(conn, monkeypatch):
    # The cap is set between the retry's worst case alone and the retry plus the batch's
    # reservation: the retry fits only once the batch is collected and its reservation
    # no longer counts.
    from xpdigest.budget import estimate_tokens, worst_case
    text = "word " * 6000
    eid = add_entry(conn, "https://a/1", [project("Old")])
    monkeypatch.setattr(v6, "fetch_article", lambda url: ArticleFetch("ok", text, None, None))
    retry_worst = worst_case(estimate_tokens(v6.CLASSIFY_SYSTEM, text), 16000, v6.MODEL, fallback=True)

    def classify_entry(client, entry, text, budget=None, max_tokens=None, retry_bad_text=True):
        budget.check(retry_worst)
        from xpdigest.classify import validate_project
        return [validate_project({**project("Retried"), **V6_TAGS})], "claude-sonnet-5-5", None
    monkeypatch.setattr(v6, "classify_entry", classify_entry)
    v6.plan_full(conn, [eid])
    client = FakeClient()
    v6.submit_full(conn, client, v6.budget_for(conn, "t"))
    reserved = v6.budget_for(conn, "t").stage_reserved()
    monkeypatch.setenv("XPD_BACKFILL_CAP_V6", f"{retry_worst + reserved / 2:.4f}")
    client.messages.batches.finish("msgbatch_1", lambda cid: succeeded(message(text=None, stop="max_tokens")))
    counts = v6.collect(conn, client)
    assert counts["CutOff, retried"] == 1
    assert conn.execute("SELECT title FROM projects").fetchone()[0] == "Retried"
