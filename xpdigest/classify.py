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
from xpdigest.fetch import ArticleFetch, fetch_article
from xpdigest.prompts import (
    CLASSIFY_PROMPT_VERSION,
    CLASSIFY_SCHEMA,
    CLASSIFY_SYSTEM,
    EXPERIENCE_TYPES,
    classify_user_message,
)
from xpdigest.triage import make_client

MODEL = "claude-sonnet-5-5"
MAX_TOKENS = 128000  # roundups can list dozens of projects; streaming keeps this safe
FALLBACK_BETA = "server-side-fallback-2026-07-01"

VERDICTS = {"yes", "no", "maybe"}
SCORES = ("novelty", "integration", "craft", "participation")
_EXPERIENCE_LOOKUP = {t.lower(): t for t in EXPERIENCE_TYPES}

# $ per million tokens (input, output). A fallback model may answer, so price each attempt.
PRICES = {
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-4-8": (5.00, 25.00),
}


class UsageTally:
    """Adds up tokens and cost across a run, including refused or invalid answers."""

    def __init__(self):
        self.calls = self.input_tokens = self.output_tokens = 0
        self.cost = 0.0
        self.unpriced = set()

    def add(self, usage, model: str) -> None:
        self.calls += 1
        attempts = getattr(usage, "iterations", None) or [usage]
        for a in attempts:
            m = getattr(a, "model", None) or model
            tokens_in = (a.input_tokens + (getattr(a, "cache_creation_input_tokens", 0) or 0)
                         + (getattr(a, "cache_read_input_tokens", 0) or 0))
            self.input_tokens += tokens_in
            self.output_tokens += a.output_tokens
            if m in PRICES:
                price_in, price_out = PRICES[m]
                self.cost += (tokens_in * price_in + a.output_tokens * price_out) / 1e6
            else:
                self.unpriced.add(m)

    def summary(self) -> str:
        text = (f"API calls: {self.calls} | input tokens: {self.input_tokens:,} | "
                f"output tokens: {self.output_tokens:,} | cost: ${self.cost:.2f}")
        if self.unpriced:
            text += f" (no price for {', '.join(sorted(self.unpriced))}; not included)"
        return text


class ClassifyFailed(Exception):
    """No usable answer for this entry. It is left without an articles row, so the next
    run tries it again."""


class Refused(ClassifyFailed):
    """Every model in the fallback chain declined."""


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

    if verdict == "no":
        # The prompt asks for these to be empty on a no; enforce it rather than trust it.
        p.update(experience_type=None, technologies=[], build_notes=None,
                 **{s: None for s in SCORES})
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

    for s in SCORES:
        v = raw.get(s)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 5):
            raise ClassifyFailed(f"{s} score out of range: {v!r}")
        p[s] = v
    p["build_notes"] = _clean_str(raw.get("build_notes"))
    return p


def _answer_text(message) -> str:
    # After a mid-stream fallback the second model continues the first one's partial
    # text, so the answer is every text block joined in order.
    return "".join(b.text for b in message.content if b.type == "text")


def classify_entry(client, entry, article_text: str | None, effort: str = "low",
                   tally: UsageTally | None = None) -> tuple[list[dict], str, object]:
    """Send one item to Sonnet. Returns (validated projects, model that answered, usage).
    tally, if given, records the tokens even when the answer is then rejected."""
    with client.beta.messages.stream(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=CLASSIFY_SYSTEM,
        messages=[{"role": "user", "content": classify_user_message(entry, article_text)}],
        output_config={
            "effort": effort,
            "format": {"type": "json_schema", "schema": CLASSIFY_SCHEMA},
        },
        betas=[FALLBACK_BETA],
        fallbacks="default",
    ) as stream:
        message = stream.get_final_message()
    if tally is not None and message.usage is not None:
        tally.add(message.usage, message.model)

    if message.stop_reason == "refusal":
        category = getattr(message.stop_details, "category", None) if message.stop_details else None
        raise Refused(f"declined by every model (category={category})")
    if message.stop_reason == "max_tokens":
        raise ClassifyFailed("answer cut off at max_tokens")

    try:
        answer = json.loads(_answer_text(message))
    except json.JSONDecodeError as exc:
        raise ClassifyFailed(f"answer is not valid JSON: {exc}")
    raw_projects = answer.get("projects")
    if not isinstance(raw_projects, list) or not raw_projects:
        raise ClassifyFailed("answer has no projects")
    return [validate_project(p) for p in raw_projects], message.model, message.usage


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
    tally = UsageTally()
    failed = []
    for entry in entries:
        fetched = fetch_article(entry["url"])
        try:
            projects, model, _usage = classify_entry(client, entry, fetched.text, tally=tally)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            raise SystemExit(f"API key rejected: {exc.message}")
        except (anthropic.APIError, ClassifyFailed, json.JSONDecodeError) as exc:
            failed.append((entry, exc))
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
        conn.commit()  # save each result as it arrives, so a crash loses nothing
        print_projects(entry, fetched, model, projects)

    report(conn)
    if failed:
        print(f"\nNot classified this run (will be retried next run): {len(failed)}")
        for entry, exc in failed:
            kind = "refused" if isinstance(exc, Refused) else "error"
            print(f"  #{entry['id']} [{kind}] {entry['title']} - {exc}")
    print("\n" + tally.summary())
    conn.close()


if __name__ == "__main__":
    main()
