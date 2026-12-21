"""Stage 2b entry point:
    python -m xpdigest.classify [--limit N] [--entry ID ...] [--reclassify] [--dry-run]

Pass 2 of classification. For each entry triaged yes or maybe, fetch the article page
(robots.txt respected), extract its main text in memory, and ask Sonnet to return one
or more projects with tags, credits and scores. Results go in the articles and projects
tables. The article text is discarded after the API call; it is never saved anywhere.
"""

import argparse
import json
import sqlite3
from collections import defaultdict

import anthropic

from xpdigest import db
from xpdigest.budget import Budget, BudgetExceeded, estimate_tokens, stopped_message, worst_case
from xpdigest.fetch import ArticleFetch, fetch_article
from xpdigest.prompts import (
    CLASSIFY_PROMPT_VERSION,
    CLASSIFY_SCHEMA,
    CLASSIFY_SYSTEM,
    ENTITY_TYPES,
    EXPERIENCE_TYPES,
    MODALITIES,
    SOURCE_DETAILS,
    classify_user_message,
)
from xpdigest.triage import make_client

MODEL = "claude-sonnet-5-5"
# max_tokens per call scales with the article: chars / 6, kept between 2,000 and 8,000. The
# budget reserves each call's worst case at that limit, so a typical article (under 12,000
# characters) reserves about a quarter of what a flat 16k did. The largest answer so far
# (entry 78, 19 projects) was about 5,400 tokens. An answer cut off at its limit is retried
# once at RETRY_MAX_TOKENS.
MIN_TOKENS = 2000
MAX_TOKENS = 8000
RETRY_MAX_TOKENS = 16000
CHARS_PER_ANSWER_TOKEN = 6


def answer_max_tokens(article_text: str | None) -> int:
    """max_tokens for one classify call (sync or batch)."""
    return max(MIN_TOKENS, min(MAX_TOKENS, len(article_text or "") // CHARS_PER_ANSWER_TOKEN))
                   # tokens; kept low because the daily cost guard reserves this much
FALLBACK_BETA = "server-side-fallback-2026-07-01"

VERDICTS = {"yes", "no", "maybe"}
SCORES = ("novelty", "integration", "craft", "participation")
_EXPERIENCE_LOOKUP = {t.lower(): t for t in EXPERIENCE_TYPES}

class ClassifyFailed(Exception):
    """No usable answer for this entry. It is left without an articles row, so the next
    run tries it again."""


class Refused(ClassifyFailed):
    """Every model in the fallback chain declined."""


class CutOff(ClassifyFailed):
    """The answer hit max_tokens before it was complete."""


class BadText(ClassifyFailed):
    """A text field holds a JSON fragment: the model wrote part of its answer's structure
    into a field. The item is retried once."""


# A text field containing either of these holds a piece of the answer's JSON, not prose.
JSON_FRAGMENTS = ('{"', '"verdict":')
TEXT_FIELDS = ("title", "brand", "agency", "fabricator", "location", "summary", "build_notes",
               "venue")


def check_text(p: dict) -> None:
    """BadText if any text field or technology tag of a validated project holds JSON."""
    values = [p.get(f) for f in TEXT_FIELDS] + list(p.get("technologies") or [])
    for v in values:
        if v and any(frag in v for frag in JSON_FRAGMENTS):
            raise BadText(f"JSON fragment in a text field: {v[:60]!r}")


def validate_v6(raw: dict) -> dict:
    """The prompt v6 fields (classify and rescore answers). Missing keys (older answers)
    give None and an empty modality list."""
    mods = raw.get("modality") or []
    if not isinstance(mods, list):
        raise ClassifyFailed("modality is not a list")
    lookup = {m.lower(): m for m in MODALITIES}
    clean = []
    for m in mods:
        m2 = lookup.get(str(m).strip().lower())
        if m2 is None:
            raise ClassifyFailed(f"unexpected modality {m!r}")
        if m2 not in clean:
            clean.append(m2)
    out = {"modality": clean}
    for key, allowed in (("entity_type", ENTITY_TYPES), ("source_detail", SOURCE_DETAILS)):
        v = raw.get(key)
        if v is not None:
            v = {a.lower(): a for a in allowed}.get(str(v).strip().lower())
            if v is None:
                raise ClassifyFailed(f"unexpected {key} {raw.get(key)!r}")
        out[key] = v
    ots = raw.get("off_the_shelf")
    if ots is not None and not isinstance(ots, bool):
        raise ClassifyFailed(f"off_the_shelf is not true/false: {ots!r}")
    out["off_the_shelf"] = ots
    out["venue"] = _clean_str(raw.get("venue"))
    return out


def validate_scores(raw: dict) -> dict:
    out = {}
    for s in SCORES:
        v = raw.get(s)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 5):
            raise ClassifyFailed(f"{s} score out of range: {v!r}")
        out[s] = v
    return out


def _clean_str(value):
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def validate_project(raw: dict) -> dict:
    """Check enum values and score ranges in code, as the schema can't enforce all of it.
    Raises ClassifyFailed on anything we can't trust."""
    verdict = str(raw.get("verdict", "")).strip().lower()
    if verdict not in VERDICTS:
        raise ClassifyFailed(f"unexpected verdict {raw.get('verdict')!r}")

    p = {
        "title": _clean_str(raw.get("title")),
        "verdict": verdict,
        "brand": _clean_str(raw.get("brand")),
        "agency": _clean_str(raw.get("agency")),
        "fabricator": _clean_str(raw.get("fabricator")),
        "location": _clean_str(raw.get("location")),
        "summary": _clean_str(raw.get("summary")),
    }
    year = raw.get("project_year")
    if year is not None and (isinstance(year, bool) or not isinstance(year, int)
                             or not 1900 <= year <= 2100):
        raise ClassifyFailed(f"project_year out of range: {year!r}")
    p["project_year"] = year
    if not p["summary"]:
        raise ClassifyFailed("project has no summary")
    if not p["title"]:
        raise ClassifyFailed("project has no title")
    p.update(validate_v6(raw))

    if verdict == "no":
        # The prompt asks for these to be empty on a no; enforce it rather than trust it.
        p.update(experience_type=None, technologies=[], build_notes=None, modality=[],
                 entity_type=None, off_the_shelf=None, source_detail=None,
                 **{s: None for s in SCORES})
        check_text(p)
        return p

    exp = raw.get("experience_type")
    if exp is not None:
        # Structured outputs don't guarantee enum capitalisation, so match case-insensitively.
        exp = _EXPERIENCE_LOOKUP.get(str(exp).strip().lower())
        if exp is None:
            raise ClassifyFailed(f"unexpected experience_type {raw.get('experience_type')!r}")
    p["experience_type"] = exp

    tags = raw.get("technologies") or []
    if not isinstance(tags, list):
        raise ClassifyFailed("technologies is not a list")
    seen = []
    for t in tags:
        t = str(t).strip().lower()
        if t and t not in seen:
            seen.append(t)
    p["technologies"] = seen

    p.update(validate_scores(raw))
    p["build_notes"] = _clean_str(raw.get("build_notes"))
    check_text(p)
    return p


def _answer_text(message) -> str:
    # After a mid-stream fallback the second model continues the first one's partial
    # text, so the answer is every text block joined in order.
    return "".join(b.text for b in message.content if b.type == "text")


def request_params(user_message: str, max_tokens: int = MAX_TOKENS, effort: str = "low") -> dict:
    """The Messages API parameters for one classify request. Shared by the synchronous call
    below and the backfill's Message Batches (Stage 6), so both send the same prompt,
    schema and effort. Batches add nothing; the synchronous call adds streaming and
    server-side fallback, which batches don't support."""
    return {
        "model": MODEL,
        "max_tokens": max_tokens,
        "system": CLASSIFY_SYSTEM,
        "messages": [{"role": "user", "content": user_message}],
        "output_config": {
            "effort": effort,
            "format": {"type": "json_schema", "schema": CLASSIFY_SCHEMA},
        },
    }


def parse_answer(message) -> list[dict]:
    """Validated projects from a finished response, or ClassifyFailed (Refused, CutOff)."""
    if message.stop_reason == "refusal":
        category = getattr(message.stop_details, "category", None) if message.stop_details else None
        raise Refused(f"declined (category={category})")
    if message.stop_reason == "max_tokens":
        raise CutOff("answer cut off at max_tokens")

    try:
        answer = json.loads(_answer_text(message))
    except json.JSONDecodeError as exc:
        raise ClassifyFailed(f"answer is not valid JSON: {exc}")
    raw_projects = answer.get("projects")
    if not isinstance(raw_projects, list) or not raw_projects:
        raise ClassifyFailed("answer has no projects")
    return [validate_project(p) for p in raw_projects]


def _call(client, entry, user_message: str, max_tokens: int, effort: str,
          budget: Budget | None):
    if budget is not None:
        budget.check(worst_case(estimate_tokens(CLASSIFY_SYSTEM, user_message), max_tokens,
                                MODEL, fallback=True))
    with client.beta.messages.stream(
        **request_params(user_message, max_tokens, effort),
        betas=[FALLBACK_BETA],
        fallbacks="default",
    ) as stream:
        message = stream.get_final_message()
    if budget is not None:
        budget.record(message.usage, message.model, entry_id=entry["id"])
    if message.stop_reason == "refusal":
        category = getattr(message.stop_details, "category", None) if message.stop_details else None
        raise Refused(f"declined by every model (category={category})")
    return parse_answer(message), message.model, message.usage


def classify_entry(client, entry, article_text: str | None, effort: str = "low",
                   budget: Budget | None = None,
                   max_tokens: int | None = None,
                   retry_bad_text: bool = True) -> tuple[list[dict], str, object]:
    """Send one item to Sonnet. Returns (validated projects, model that answered, usage).
    max_tokens defaults to answer_max_tokens(article_text); an answer cut off at that limit
    is retried once at RETRY_MAX_TOKENS, and one with a JSON fragment in a text field is
    retried once at the same limit (unless retry_bad_text is False). budget, if given, is checked before each call
    against that call's worst case (BudgetExceeded stops it) and records the cost even when
    the answer is then rejected."""
    user_message = classify_user_message(entry, article_text)
    limit = max_tokens or answer_max_tokens(article_text)
    try:
        return _call(client, entry, user_message, limit, effort, budget)
    except CutOff:
        if limit >= RETRY_MAX_TOKENS:
            raise
        return _call(client, entry, user_message, RETRY_MAX_TOKENS, effort, budget)
    except BadText:
        if not retry_bad_text:
            raise
        return _call(client, entry, user_message, limit, effort, budget)  # once; a second BadText fails


def print_projects(entry, fetched: ArticleFetch, model: str, projects: list[dict]) -> None:
    basis = "full text" if fetched.status == "ok" else f"feed summary ({fetched.status})"
    print(f"\n=== #{entry['id']} [{entry['source']}] {entry['title']}")
    print(f"    {entry['url']}")
    print(f"    basis: {basis} | image: {fetched.image_url or '-'} | model: {model}"
          f" | projects: {len(projects)}")
    for i, p in enumerate(projects, 1):
        print(f"  --- project {i}")
        for field in db.PROJECT_FIELDS:
            value = p[field]
            if field == "technologies":
                value = ", ".join(value) or "-"
            print(f"    {field:>15}: {'-' if value is None else value}")


def report(conn: sqlite3.Connection) -> None:
    """Totals per source across every entry processed so far, plus fetch failures."""
    rows = conn.execute(
        """SELECT e.id, e.source, e.title, t.verdict AS triage, a.fetch_status,
                  SUM(p.verdict = 'yes') AS yes_projects, COUNT(p.id) AS n_projects
           FROM articles a
           JOIN entries e ON e.id = a.entry_id
           JOIN triage t ON t.entry_id = e.id
           LEFT JOIN projects p ON p.entry_id = e.id
           GROUP BY e.id ORDER BY e.source, e.id"""
    ).fetchall()
    per = defaultdict(lambda: dict(t_yes=0, t_maybe=0, confirmed=0, other=0, projects=0))
    for r in rows:
        s = per[r["source"]]
        s["t_yes" if r["triage"] == "yes" else "t_maybe"] += 1
        s["confirmed" if r["yes_projects"] else "other"] += 1
        s["projects"] += r["n_projects"]

    print("\nTotals for every entry classified so far")
    print(f"{'source':<20} {'triage yes':>10} {'triage maybe':>12} {'confirmed yes':>13}"
          f" {'maybe/no':>8} {'projects':>8}")
    for source in sorted(per):
        s = per[source]
        print(f"{source:<20} {s['t_yes']:>10} {s['t_maybe']:>12} {s['confirmed']:>13}"
              f" {s['other']:>8} {s['projects']:>8}")

    failures = [r for r in rows if r["fetch_status"] != "ok"]
    print(f"\nFetch failures (classified from feed summary): {len(failures)}")
    for r in failures:
        print(f"  #{r['id']} [{r['source']}] {r['fetch_status']}: {r['title']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Classify triaged entries with Claude Sonnet.")
    parser.add_argument("--limit", type=int, help="classify at most this many entries")
    parser.add_argument("--entry", type=int, action="append", metavar="ID",
                        help="only these entry ids (repeat for several)")
    parser.add_argument("--reclassify", action="store_true",
                        help="also redo entries classified with an older prompt version; "
                             "their old projects are replaced")
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch one article and print the full prompt; no API call, "
                             "nothing saved")
    args = parser.parse_args()

    conn = db.connect()
    entries = db.entries_needing_classification(
        conn, 1 if args.dry_run else args.limit, args.entry,
        reclassify_below=CLASSIFY_PROMPT_VERSION if args.reclassify else None)
    if not entries:
        print("Nothing to classify.")
        return

    if args.dry_run:
        entry = entries[0]
        fetched = fetch_article(entry["url"])
        print(f"fetch_status: {fetched.status} | image_url: {fetched.image_url}\n")
        # Terminal only: the article text is part of the prompt and is never written anywhere.
        print("=== SYSTEM ===\n" + CLASSIFY_SYSTEM + "\n\n=== USER ===\n"
              + classify_user_message(entry, fetched.text))
        return

    client = make_client()
    budget = Budget(conn, "classify")
    failed, set_aside, stopped = [], [], None
    for entry in entries:
        fetched = fetch_article(entry["url"])
        try:
            projects, model, _usage = classify_entry(client, entry, fetched.text, budget=budget)
        except BudgetExceeded as exc:
            stopped = exc
            break
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            raise SystemExit(f"API key rejected: {exc.message}")
        except (anthropic.APIError, ClassifyFailed, json.JSONDecodeError) as exc:
            count = db.record_failure(conn, entry["id"], "classify", str(exc))
            conn.commit()
            (set_aside if count >= db.MAX_FAILURES else failed).append((entry, exc))
            print(f"\n[FAILED] #{entry['id']} {entry['title']} - {exc}")
            continue
        finally:
            fetched.text = None  # drop the article text as soon as the call is done

        db.insert_classification(
            conn, entry["id"],
            basis="full_text" if fetched.status == "ok" else "feed_summary",
            fetch_status=fetched.status, image_url=fetched.image_url, model=model,
            prompt_version=CLASSIFY_PROMPT_VERSION, projects=projects,
        )
        db.clear_failure(conn, entry["id"], "classify")
        conn.commit()  # save each result as it arrives, so a crash loses nothing
        print_projects(entry, fetched, model, projects)

    report(conn)
    for label, items in (("Not classified this run (will be retried next run)", failed),
                         (f"Set aside after {db.MAX_FAILURES} failures (retry with --entry ID)",
                          set_aside)):
        if items:
            print(f"\n{label}: {len(items)}")
            for entry, exc in items:
                kind = "refused" if isinstance(exc, Refused) else "error"
                print(f"  #{entry['id']} [{kind}] {entry['title']} - {exc}")
    if stopped:
        print("\n" + stopped_message("classify", stopped))
    print("\n" + budget.summary())
    conn.close()


if __name__ == "__main__":
    main()
