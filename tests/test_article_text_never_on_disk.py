"""CLAUDE.md rule: article text is never written to the database, a file, or a log.

Runs the real classify command end to end: real page parsing and text extraction
(trafilatura), real SQLite writes, and a fake API client. The fake article contains a
unique marker string. After each code path, the test fails if that marker appears in
any file written during the run, in log output, or (except for --dry-run, which may
print to the terminal) in the run's printed output.
"""

import builtins
import io
import logging
import sys
import tempfile
import time
import urllib.request
import urllib.robotparser
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import anthropic
import pytest

from xpdigest import classify, db, fetch

MARKER = "QZXV-ARTICLE-TEXT-MARKER-5521"
ROOT = Path(__file__).resolve().parent.parent
URL = "https://example.com/kinetic-wall"

PARAGRAPH = (f"The installation uses 120 servo-driven louvres that respond to visitors. {MARKER} "
             "Sensors in the floor track each person and the wall ripples as they pass by. ")
PAGE = (
    "<html><head><title>Kinetic wall</title>"
    '<meta property="og:image" content="/img/wall.jpg"></head><body><article>'
    "<h1>Kinetic wall opens in Miami</h1>"
    + "".join(f"<p>{PARAGRAPH * 3}</p>" for _ in range(4))
    + "</article></body></html>"
).encode("utf-8")

ANSWER = ('{"projects": [{"title": "Kinetic wall", "verdict": "yes", "experience_type": "public art", '
          '"technologies": ["kinetic louvre wall"], "brand": null, "agency": "Studio X", '
          '"fabricator": null, "location": "Miami, USA", "novelty": 3, "integration": 5, '
          '"craft": 3, "participation": 3, "build_notes": "servo louvres", '
          '"summary": "One. Two."}]}')


class FakeResponse:
    def __init__(self):
        self.headers = SimpleNamespace(get_content_charset=lambda: "utf-8")

    def read(self):
        return PAGE

    def geturl(self):
        return URL

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeClient:
    """Records the prompt it was sent and answers according to the scenario."""

    def __init__(self, scenario):
        self.prompts = []
        texts = {"success": [ANSWER], "bad_json": ["not json"], "refusal": []}.get(scenario, [])
        stop = "refusal" if scenario == "refusal" else "end_turn"
        message = SimpleNamespace(
            stop_reason=stop, model=classify.MODEL, usage=None,
            stop_details=SimpleNamespace(category=None),
            content=[SimpleNamespace(type="text", text=t) for t in texts])

        @contextmanager
        def stream(**kwargs):
            self.prompts.append(kwargs["messages"][0]["content"])
            if scenario == "api_error":
                raise anthropic.APIConnectionError(request=None)
            yield SimpleNamespace(get_final_message=lambda: message)

        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=stream))


def _files_containing_marker(paths) -> list[str]:
    hits = []
    for path in paths:
        try:
            if MARKER.encode() in Path(path).read_bytes():
                hits.append(str(path))
        except (OSError, IsADirectoryError):
            pass
    return hits


def _recently_changed_project_files(since: float) -> list[Path]:
    skip = {".git", ".venv", "__pycache__", ".pytest_cache"}
    return [p for p in ROOT.rglob("*")
            if p.is_file() and not skip & set(p.relative_to(ROOT).parts)
            and p.stat().st_mtime >= since]


@pytest.mark.parametrize("scenario", ["success", "bad_json", "refusal", "api_error", "dry_run"])
def test_article_text_never_reaches_disk_or_logs(scenario, tmp_path, monkeypatch, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    started = time.time() - 1

    # Every temp file goes under tmp_path, so the scan below sees it.
    for var in ("TMP", "TEMP", "TMPDIR"):
        monkeypatch.setenv(var, str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    # Record every file opened for writing through Python's open().
    written = []
    real_open = builtins.open

    def recording_open(file, mode="r", *args, **kwargs):
        if any(c in mode for c in "wax+"):
            written.append(file)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", recording_open)
    monkeypatch.setattr(io, "open", recording_open)

    # A temporary database with one entry triaged "yes".
    db_path = tmp_path / "test.db"
    real_connect = db.connect
    conn = real_connect(db_path)
    db.insert_entry(conn, {"url": URL, "title": "Kinetic wall", "summary": "A wall that moves.",
                           "published_at": None, "source": "Test", "feed_url": "f"})
    db.insert_triage(conn, 1, {"verdict": "yes", "reason": "r"}, "m", 1)
    conn.commit()
    conn.close()
    monkeypatch.setattr(db, "connect", lambda *a, **k: real_connect(db_path))

    # Network: allow by robots.txt, serve the fake page. Extraction is real.
    allow_all = urllib.robotparser.RobotFileParser()
    allow_all.allow_all = True
    monkeypatch.setattr(fetch, "_robots_for", lambda url: allow_all)
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: FakeResponse())

    client = FakeClient(scenario)
    monkeypatch.setattr(classify, "make_client", lambda: client)
    argv = ["classify", "--dry-run"] if scenario == "dry_run" else ["classify"]
    monkeypatch.setattr(sys, "argv", argv)

    classify.main()
    out = capsys.readouterr()

    # The test only means something if the article text actually went through the code.
    if scenario == "dry_run":
        assert MARKER in out.out, "dry run should print the article text to the terminal"
    else:
        assert client.prompts and MARKER in client.prompts[0], "article text never reached the prompt"
        assert MARKER not in out.out + out.err, "article text appeared in the run's printed output"

    assert MARKER not in caplog.text, "article text appeared in log output"
    candidates = set(tmp_path.rglob("*")) | set(written) | set(_recently_changed_project_files(started))
    hits = _files_containing_marker(candidates)
    assert not hits, f"article text written to disk: {hits}"

    # The database itself: articles row present on success, and never the text.
    check = real_connect(db_path)
    rows = check.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    check.close()
    assert rows == (1 if scenario == "success" else 0)


# ---- Stage 6: the backfill's batch path ------------------------------------------------

def test_backfill_batch_text_never_reaches_disk_or_logs(tmp_path, monkeypatch, capsys, caplog):
    """Test 4 of the Stage 6 plan. The page is fetched and parsed for real, sent in a fake
    Message Batch, collected, and the database exported to SQL text as the workflow does.
    The marker must reach the batch request and nothing else."""
    from xpdigest import backfill, sitemaps, sync

    caplog.set_level(logging.DEBUG)
    started = time.time() - 1
    for var in ("TMP", "TEMP", "TMPDIR"):
        monkeypatch.setenv(var, str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    written = []
    real_open = builtins.open

    def recording_open(file, mode="r", *args, **kwargs):
        if any(c in mode for c in "wax+"):
            written.append(file)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", recording_open)
    monkeypatch.setattr(io, "open", recording_open)

    allow_all = urllib.robotparser.RobotFileParser()
    allow_all.allow_all = True
    monkeypatch.setattr(fetch, "_robots_for", lambda url: allow_all)
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: FakeResponse())

    db_path = tmp_path / "test.db"
    conn = db.connect(db_path)
    backfill.store_found(conn, "bizbash", [sitemaps.Found(URL, "2025-01-01", "BizBash", "sm")])
    db.insert_triage(conn, 1, {"verdict": "yes", "reason": "r"}, "m", 1, basis="url")
    conn.commit()

    sent = []
    message = SimpleNamespace(stop_reason="end_turn", model=classify.MODEL, stop_details=None,
                              usage=SimpleNamespace(input_tokens=100, output_tokens=10),
                              content=[SimpleNamespace(type="text", text=ANSWER)])
    batches = SimpleNamespace(
        create=lambda requests: sent.extend(requests) or SimpleNamespace(id="msgbatch_1"),
        list=lambda limit=20: iter([SimpleNamespace(id="msgbatch_1", processing_status="ended")]),
        retrieve=lambda bid: SimpleNamespace(id=bid, processing_status="ended"),
        results=lambda bid: iter([SimpleNamespace(
            custom_id="bf-e1", result=SimpleNamespace(type="succeeded", message=message))]),
        delete=lambda bid: None)
    client = SimpleNamespace(messages=SimpleNamespace(batches=batches))
    budget = backfill.Budget(conn, "backfill-classify", limit=10, pool="backfill", stage="bizbash")

    backfill.submit(conn, "bizbash", client, budget)
    backfill.collect(conn, client, {"bizbash": budget})
    conn.close()
    sync.export(db_path, tmp_path / "xpdigest.sql")
    out = capsys.readouterr()

    assert sent and MARKER in sent[0]["params"]["messages"][0]["content"], \
        "article text never reached the batch request"
    assert MARKER not in out.out + out.err, "article text appeared in printed output"
    assert MARKER not in caplog.text, "article text appeared in log output"
    candidates = set(tmp_path.rglob("*")) | set(written) | set(_recently_changed_project_files(started))
    hits = _files_containing_marker(candidates)
    assert not hits, f"article text written to disk: {hits}"
    check = db.connect(db_path)
    assert check.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 1
    assert check.execute("SELECT title FROM entries").fetchone()[0] == "Kinetic wall"
    check.close()
