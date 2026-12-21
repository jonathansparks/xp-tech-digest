"""Daily cost limit: a fake client reports realistic usage, so no real API calls are made."""

import json
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from xpdigest import budget, classify, db
from xpdigest.budget import Budget, BudgetExceeded

PROJECT = {"title": "Kinetic wall", "verdict": "yes", "experience_type": "public art",
           "technologies": ["kinetic wall"], "brand": None, "agency": "Studio X",
           "fabricator": None, "location": None, "project_year": None, "novelty": 3,
           "integration": 3, "craft": 3, "participation": 3, "build_notes": None,
           "summary": "One. Two."}


def usage(tokens_in, tokens_out, model=None, iterations=None):
    return SimpleNamespace(input_tokens=tokens_in, output_tokens=tokens_out, model=model,
                           cache_creation_input_tokens=0, cache_read_input_tokens=0,
                           iterations=iterations)


class CostlyClient:
    """Each classify call reports 5,000 input and 2,000 output tokens: $0.03 on Sonnet."""

    def __init__(self):
        self.calls = 0

        @contextmanager
        def stream(**kwargs):
            self.calls += 1
            message = SimpleNamespace(
                stop_reason="end_turn", model="claude-sonnet-5-5", stop_details=None,
                content=[SimpleNamespace(type="text", text=json.dumps({"projects": [PROJECT]}))],
                usage=usage(5000, 2000))
            yield SimpleNamespace(get_final_message=lambda: message)

        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=stream))


def seed(conn, n):
    for i in range(n):
        db.insert_entry(conn, {"url": f"https://example.com/{i}", "title": f"T{i}",
                               "summary": "S", "published_at": None, "source": "Test",
                               "feed_url": "https://example.com/feed"})
        db.insert_triage(conn, i + 1, {"verdict": "yes", "reason": "r"}, "m", 1)
    conn.commit()


def test_fallback_attempts_are_priced_at_their_own_model():
    u = usage(0, 0, iterations=[usage(1000, 1000, "claude-sonnet-5-5"),
                                usage(1000, 1000, "claude-opus-5-5")])
    cost, unpriced = budget.usage_cost(u, "claude-opus-5-5")
    assert cost == pytest.approx((1000 * 2 + 1000 * 10 + 1000 * 4 + 1000 * 20) / 1e6)
    assert not unpriced


def test_unknown_model_is_priced_at_the_highest_rate():
    cost, unpriced = budget.usage_cost(usage(1_000_000, 0, "claude-new-model"), "x")
    assert cost == pytest.approx(budget.MAX_PRICE[0])
    assert unpriced == {"claude-new-model"}


def test_one_classify_worst_case_fits_under_the_default_limit():
    # The largest roundup so far is about 53k characters: ~21k tokens with the prompt, and
    # the full 8,000-token answer limit. Even its cut-off retry at 16k fits under $1.
    worst = budget.worst_case(21_000, classify.MAX_TOKENS, classify.MODEL, fallback=True)
    retry = budget.worst_case(21_000, classify.RETRY_MAX_TOKENS, classify.MODEL, fallback=True)
    assert worst < 0.45 and retry < budget.DEFAULT_LIMIT


def test_spend_from_earlier_runs_today_counts(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    b1 = Budget(conn, "classify", limit=0.10)
    b1.record(usage(5000, 2000, "claude-sonnet-5-5"), "claude-sonnet-5-5")
    b2 = Budget(conn, "classify", limit=0.10)  # a second run the same day
    assert b2.spent_today() == pytest.approx(0.03)
    with pytest.raises(BudgetExceeded):
        b2.check(0.08)
    b2.check(0.07)


def test_classify_stops_before_going_over_the_limit(tmp_path, monkeypatch, capsys):
    from xpdigest.fetch import ArticleFetch

    path = tmp_path / "t.db"
    conn = db.connect(path)
    seed(conn, 5)
    conn.close()
    real_connect = db.connect
    monkeypatch.setattr(db, "connect", lambda *a, **k: real_connect(path))
    monkeypatch.setattr(classify, "fetch_article", lambda url: ArticleFetch("no_text", None, None))
    client = CostlyClient()
    monkeypatch.setattr(classify, "make_client", lambda: client)
    # Summary only, so each call may write 2,000 tokens: worst case about $0.10 with the v6
    # prompt (Sonnet writing them all, plus a top-rate fallback model doing the same). Each
    # real call costs $0.03. With a $0.17 limit three calls fit ($0.06 spent + $0.10); the
    # fourth ($0.09 spent + $0.10) does not.
    monkeypatch.setenv(budget.LIMIT_ENV, "0.17")
    monkeypatch.setattr(sys, "argv", ["classify"])
    classify.main()
    out = capsys.readouterr().out

    conn = real_connect(path)
    spent = conn.execute("SELECT SUM(cost) FROM api_spend").fetchone()[0]
    assert spent <= 0.17
    assert client.calls == 3
    assert client.calls == conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    assert 0 < client.calls < 5
    assert "STOPPED AT DAILY COST LIMIT" in out

    # A second run the same day must not start a call either.
    before = client.calls
    classify.main()
    assert client.calls == before


def test_bad_limit_value_stops_the_run(monkeypatch):
    monkeypatch.setenv(budget.LIMIT_ENV, "one dollar")
    with pytest.raises(SystemExit):
        budget.daily_limit()
    monkeypatch.setenv(budget.LIMIT_ENV, "")
    assert budget.daily_limit() == budget.DEFAULT_LIMIT


def test_entry_set_aside_after_repeated_failures(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    seed(conn, 1)
    assert len(db.entries_needing_classification(conn)) == 1
    for _ in range(db.MAX_FAILURES):
        db.record_failure(conn, 1, "classify", "answer cut off at max_tokens")
    assert db.entries_needing_classification(conn) == []
    # Naming it by id still retries it.
    assert len(db.entries_needing_classification(conn, entry_ids=[1])) == 1


class TypicalClient:
    """Real-world prices: a typical classify call is about 4,000 input and 500 output tokens,
    $0.013 on Sonnet (the v4 reclassify averaged $0.013 an entry). Records max_tokens sent;
    answers cut off once if cut_off_first is set."""

    def __init__(self, cut_off_first=False):
        self.max_tokens = []
        self.cut_off = cut_off_first

        @contextmanager
        def stream(**kwargs):
            self.max_tokens.append(kwargs["max_tokens"])
            stop = "max_tokens" if self.cut_off else "end_turn"
            self.cut_off = False
            message = SimpleNamespace(
                stop_reason=stop, model="claude-sonnet-5-5", stop_details=None,
                content=[SimpleNamespace(type="text", text=json.dumps({"projects": [PROJECT]}))],
                usage=usage(4000, 500))
            yield SimpleNamespace(get_final_message=lambda: message)

        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=stream))


def run_classify(tmp_path, monkeypatch, n, text_chars, client):
    from xpdigest.fetch import ArticleFetch

    path = tmp_path / "t.db"
    conn = db.connect(path)
    seed(conn, n)
    conn.close()
    real_connect = db.connect
    monkeypatch.setattr(db, "connect", lambda *a, **k: real_connect(path))
    monkeypatch.setattr(classify, "fetch_article",
                        lambda url: ArticleFetch("ok", "x" * text_chars, None))
    monkeypatch.setattr(classify, "make_client", lambda: client)
    monkeypatch.setattr(sys, "argv", ["classify"])
    classify.main()
    return real_connect(path)


def test_thirty_typical_entries_fit_in_one_dollar_day(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(budget.LIMIT_ENV, "1.00")
    client = TypicalClient()
    conn = run_classify(tmp_path, monkeypatch, 30, 8000, client)   # a typical 8k-char article
    assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 30
    assert "STOPPED" not in capsys.readouterr().out
    assert set(client.max_tokens) == {classify.MIN_TOKENS}
    spent = conn.execute("SELECT SUM(cost) FROM api_spend").fetchone()[0]
    assert spent == pytest.approx(30 * 0.013)


def test_max_tokens_scales_with_article_and_cut_off_retries_at_16k(tmp_path, monkeypatch):
    assert classify.answer_max_tokens(None) == 2000
    assert classify.answer_max_tokens("x" * 30_000) == 5000
    assert classify.answer_max_tokens("x" * 200_000) == 8000
    monkeypatch.setenv(budget.LIMIT_ENV, "1.00")
    client = TypicalClient(cut_off_first=True)
    conn = run_classify(tmp_path, monkeypatch, 1, 30_000, client)
    assert client.max_tokens == [5000, classify.RETRY_MAX_TOKENS]
    assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM api_spend").fetchone()[0] == 2  # both calls paid


def test_one_dollar_day_handles_at_least_sixty_typical_entries(tmp_path, monkeypatch, capsys):
    # With a flat 16k max_tokens the worst case was about $0.60 a call, so a $1 day stopped
    # after about $0.40 of real spend (~30 entries). Scaled max_tokens reserves about $0.11.
    monkeypatch.setenv(budget.LIMIT_ENV, "1.00")
    conn = run_classify(tmp_path, monkeypatch, 100, 8000, TypicalClient())
    done = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    assert 60 <= done < 100
    assert "STOPPED AT DAILY COST LIMIT" in capsys.readouterr().out
    assert conn.execute("SELECT SUM(cost) FROM api_spend").fetchone()[0] <= 1.00
