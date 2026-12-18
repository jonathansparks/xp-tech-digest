"""Stage 2a entry point: python -m xpdigest.triage [--limit N] [--dry-run]

Pass 1 of classification. Haiku reads each untriaged entry's title and feed summary
and returns yes / no / maybe plus a short reason. Results go in the triage table.
"""

import argparse
import json
import os
import tomllib
from collections import Counter
from pathlib import Path

import anthropic
from dotenv import load_dotenv

from xpdigest import db
from xpdigest.budget import Budget, BudgetExceeded, estimate_tokens, stopped_message, worst_case
from xpdigest.prompts import (
    TRIAGE_PROMPT_VERSION,
    TRIAGE_SCHEMA,
    TRIAGE_SYSTEM,
    triage_user_message,
)

MODEL = "claude-haiku-5-5"
ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
FIXTURES_FILE = ROOT / "tests" / "fixtures" / "known_positives.toml"
MAX_TOKENS = 2000  # covers thinking plus the short JSON answer


def load_fixtures(path: Path = FIXTURES_FILE) -> list[dict]:
    return tomllib.loads(path.read_text(encoding="utf-8"))["item"]


class TriageFailed(Exception):
    """The model answered but gave no usable verdict. The entry is left for the next run."""


def triage_entry(client, entry, budget: Budget | None = None, *, system: str = TRIAGE_SYSTEM,
                 user_message: str | None = None) -> dict:
    """Send one entry to the model. Returns {"verdict": ..., "reason": ...}.
    budget, if given, is checked before the call and records its cost.
    system and user_message default to the feed triage prompt; the backfill (Stage 6)
    passes the URL-only prompt instead."""
    if user_message is None:
        user_message = triage_user_message(entry)
    if budget is not None:
        budget.check(worst_case(estimate_tokens(system, user_message), MAX_TOKENS,
                                MODEL, fallback=False))
    response = client.messages.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=system,
        messages=[{"role": "user", "content": user_message}],
        output_config={
            "effort": "low",
            "format": {"type": "json_schema", "schema": TRIAGE_SCHEMA},
        },
    )
    if budget is not None:
        budget.record(response.usage, getattr(response, "model", None) or MODEL,
                      entry_id=entry["id"])
    if response.stop_reason == "refusal":
        # Haiku has no server-side fallback. Send the entry on to the full read
        # rather than dropping it.
        return {"verdict": "maybe", "reason": "triage model declined; needs full read"}
    if response.stop_reason == "max_tokens":
        raise TriageFailed("answer cut off at max_tokens")

    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:
        raise TriageFailed(f"no text in response (stop_reason={response.stop_reason})")
    result = json.loads(text)
    if result.get("verdict") not in ("yes", "no", "maybe"):
        raise TriageFailed(f"unexpected verdict: {result.get('verdict')!r}")
    return {"verdict": result["verdict"], "reason": str(result.get("reason", "")).strip()}


def make_client() -> anthropic.Anthropic:
    load_dotenv(ENV_FILE)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit(f"ANTHROPIC_API_KEY not set. Add it to {ENV_FILE} (see .env.example).")
    return anthropic.Anthropic()


def run_fixtures(client) -> None:
    """Run the known-positive fixtures through triage and report pass/miss. Saves nothing."""
    items = load_fixtures()
    passed = 0
    for item in items:
        try:
            result = triage_entry(client, item)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            raise SystemExit(f"API key rejected: {exc.message}")
        except (anthropic.APIError, TriageFailed, json.JSONDecodeError) as exc:
            print(f"[FAILED] {item['title']} - {exc}")
            continue
        ok = result["verdict"] in item["expect"]
        passed += ok
        print(f"[{'PASS' if ok else 'MISS'} {result['verdict']:>5}] {item['title']} - {result['reason']}")
    print(f"\n{passed}/{len(items)} passed")


def main() -> None:
    parser = argparse.ArgumentParser(description="Triage untriaged entries with Claude Haiku.")
    parser.add_argument("--limit", type=int, help="triage at most this many entries")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the prompt for the next entry and exit; no API call")
    parser.add_argument("--fixtures", action="store_true",
                        help="triage the made-up items in tests/fixtures/known_positives.toml; "
                             "nothing is saved")
    args = parser.parse_args()

    if args.fixtures:
        run_fixtures(make_client())
        return

    conn = db.connect()
    entries = db.entries_needing_triage(conn, 1 if args.dry_run else args.limit)
    if not entries:
        print("Nothing to triage.")
        return

    if args.dry_run:
        print("=== SYSTEM ===\n" + TRIAGE_SYSTEM + "\n\n=== USER ===\n" + triage_user_message(entries[0]))
        return

    client = make_client()
    budget = Budget(conn, "triage")
    counts = Counter()
    failed = 0
    stopped = None
    for entry in entries:
        try:
            result = triage_entry(client, entry, budget=budget)
        except BudgetExceeded as exc:
            stopped = exc
            break
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            raise SystemExit(f"API key rejected: {exc.message}")
        except (anthropic.APIError, TriageFailed, json.JSONDecodeError) as exc:
            failed += 1
            db.record_failure(conn, entry["id"], "triage", str(exc))
            conn.commit()
            print(f"[FAILED] {entry['title']} - {exc}")
            continue
        db.insert_triage(conn, entry["id"], result, MODEL, TRIAGE_PROMPT_VERSION)
        db.clear_failure(conn, entry["id"], "triage")
        conn.commit()  # save each result as it arrives, so a crash loses nothing
        counts[result["verdict"]] += 1
        print(f"[{result['verdict']:>5}] {entry['title']} - {result['reason']}")

    print(f"\nyes: {counts['yes']}  maybe: {counts['maybe']}  no: {counts['no']}  failed: {failed}")
    if stopped:
        print(stopped_message("triage", stopped))
    print(budget.summary())
    conn.close()


if __name__ == "__main__":
    main()
