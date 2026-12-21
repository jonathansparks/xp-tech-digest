"""Daily cost limit for API calls (Stage 5).

Every API call is priced from its reported token usage and written to the api_spend
table. Before each call, the caller asks check() whether today's spend plus the worst
case for that call stays within the limit; if not, BudgetExceeded is raised and the run
stops cleanly. Entries not reached wait for the next day.

The limit is read from the XPD_DAILY_LIMIT_USD environment variable (a GitHub repository
variable in Actions), default $1.00. "Today" is the UTC calendar day, and spend from
every run that day counts, so re-running a workflow can't double the limit.
"""

import os
import sqlite3
from datetime import datetime, timezone

LIMIT_ENV = "XPD_DAILY_LIMIT_USD"
DEFAULT_LIMIT = 1.00
# Stage 6: the backfill's own limit per UTC day, separate from the daily run's.
BACKFILL_LIMIT_ENV = "XPD_BACKFILL_LIMIT_USD"
BACKFILL_DEFAULT_LIMIT = 10.00
# Stage 6: lifetime cap per backfill stage, across all runs: XPD_BACKFILL_CAP_<STAGE>.
# A stage with no default must have its cap set before it can spend anything.
STAGE_CAP_ENV = "XPD_BACKFILL_CAP_{}"
# v6 (2026-12-21): the owner's $5 for all of prompt v6, less $1.13 spent on the local test.
STAGE_CAP_DEFAULTS = {"bizbash": 20.00, "v6": 3.87}
# Message Batches are billed at half the normal price (platform.claude.com, 2026-12-18).
BATCH_DISCOUNT = 0.5

# $ per million tokens (input, output), from platform.claude.com model pages, 2026-12-18.
# Haiku's price applies to prompts up to 100k tokens; triage prompts are far smaller.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-4-8": (5.00, 25.00),
}
# A model missing from PRICES (for example a new fallback model) is priced at the most
# expensive rate known, so an unknown price can only make the guard stricter.
MAX_PRICE = (max(p[0] for p in PRICES.values()), max(p[1] for p in PRICES.values()))

CHARS_PER_TOKEN = 3  # rough and on the high side for English; used only for worst cases


class BudgetExceeded(Exception):
    """The next call could take today's spend past the limit."""


def price(model: str) -> tuple[float, float]:
    return PRICES.get(model, MAX_PRICE)


def call_cost(tokens_in: int, tokens_out: int, model: str, batch: bool = False) -> float:
    price_in, price_out = price(model)
    cost = (tokens_in * price_in + tokens_out * price_out) / 1e6
    return cost * BATCH_DISCOUNT if batch else cost


def estimate_tokens(*texts: str | None) -> int:
    return sum(len(t or "") for t in texts) // CHARS_PER_TOKEN + 1


def worst_case(input_tokens: int, max_tokens: int, model: str, fallback: bool,
               batch: bool = False) -> float:
    """Most one call can cost: the model writes max_tokens. With server-side fallback the
    refused attempt can be billed too and a second model, priced at the top rate, may write
    max_tokens again."""
    cost = call_cost(input_tokens, max_tokens, model, batch)
    if fallback:
        cost += call_cost(input_tokens, max_tokens, "unknown-most-expensive")
    return cost


def usage_cost(usage, model: str, batch: bool = False) -> tuple[float, set[str]]:
    """Cost of one response from its usage. With a fallback chain, each attempt is listed
    in usage.iterations with its own model and priced at that model's rate. Returns
    (cost, models with no known price)."""
    total, unpriced = 0.0, set()
    for a in getattr(usage, "iterations", None) or [usage]:
        m = getattr(a, "model", None) or model
        if m not in PRICES:
            unpriced.add(m)
        tokens_in = (a.input_tokens + (getattr(a, "cache_creation_input_tokens", 0) or 0)
                     + (getattr(a, "cache_read_input_tokens", 0) or 0))
        total += call_cost(tokens_in, a.output_tokens, m, batch)
    return total, unpriced


def _dollars_from_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise SystemExit(f"{name} must be a number of dollars, got {raw!r}")
    if value < 0:
        raise SystemExit(f"{name} can't be negative, got {raw!r}")
    return value


def daily_limit() -> float:
    return _dollars_from_env(LIMIT_ENV, DEFAULT_LIMIT)


def backfill_daily_limit() -> float:
    return _dollars_from_env(BACKFILL_LIMIT_ENV, BACKFILL_DEFAULT_LIMIT)


def stage_cap(stage: str) -> float:
    name = STAGE_CAP_ENV.format(stage.upper())
    if stage not in STAGE_CAP_DEFAULTS and not os.environ.get(name, "").strip():
        raise SystemExit(f"No cost cap set for backfill stage {stage!r}: set {name} "
                         "(US dollars, for the whole stage) before running it.")
    return _dollars_from_env(name, STAGE_CAP_DEFAULTS.get(stage, 0.0))


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class Budget:
    """Tracks spend for one step of one run and enforces the daily limit."""

    def __init__(self, conn: sqlite3.Connection, step: str, limit: float | None = None,
                 pool: str = "daily", stage: str | None = None):
        self.conn = conn
        self.step = step
        self.pool = pool  # Stage 6: 'daily' and 'backfill' spend are counted separately
        self.stage = stage  # Stage 6: backfill stage, for its lifetime cap
        self.cap = stage_cap(stage) if pool == "backfill" and stage else None
        if limit is None:
            limit = backfill_daily_limit() if pool == "backfill" else daily_limit()
        self.limit = limit
        self.calls = self.input_tokens = self.output_tokens = 0
        self.cost = 0.0  # this run, this step
        self.unpriced: set[str] = set()

    def spent_today(self) -> float:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(cost), 0) FROM api_spend WHERE substr(at, 1, 10) = ? "
            "AND pool = ?", (_today(), self.pool)).fetchone()
        return row[0]

    def reserved_today(self) -> float:
        """Stage 6: worst-case cost of batches sent today whose results aren't in yet."""
        if self.pool != "backfill":
            return 0.0
        return self.conn.execute(
            "SELECT COALESCE(SUM(reserved), 0) FROM batches WHERE status = 'open' "
            "AND substr(submitted_at, 1, 10) = ?", (_today(),)).fetchone()[0]

    def stage_spent(self) -> float:
        return self.conn.execute(
            "SELECT COALESCE(SUM(cost), 0) FROM api_spend WHERE pool = 'backfill' AND stage = ?",
            (self.stage,)).fetchone()[0]

    def stage_reserved(self) -> float:
        return self.conn.execute(
            "SELECT COALESCE(SUM(reserved), 0) FROM batches WHERE status = 'open' AND stage = ?",
            (self.stage,)).fetchone()[0]

    def check(self, worst: float) -> None:
        """Raise BudgetExceeded if a call (or a whole batch) that could cost `worst` might
        take today's spend past the daily limit, or a backfill stage past its cap. Open
        batch reservations count as spent until their real cost is recorded."""
        spent = self.spent_today() + self.reserved_today()
        if spent + worst > self.limit:
            raise BudgetExceeded(
                f"spent ${spent:.2f} of ${self.limit:.2f} today; the next call could cost up "
                f"to ${worst:.2f}")
        if self.cap is not None:
            stage_total = self.stage_spent() + self.stage_reserved()
            if stage_total + worst > self.cap:
                raise BudgetExceeded(
                    f"stage {self.stage} has used ${stage_total:.2f} of its ${self.cap:.2f} cap "
                    f"(spent plus open batches); the next call could cost up to ${worst:.2f}")

    def record(self, usage, model: str, entry_id: int | None = None, batch: bool = False) -> float:
        """Price one response and save it at once, so the spend counts even if the answer
        is then rejected or the run crashes."""
        if usage is None:
            return 0.0
        cost, unpriced = usage_cost(usage, model, batch)
        self.unpriced |= unpriced
        self.calls += 1
        for a in getattr(usage, "iterations", None) or [usage]:
            self.input_tokens += (a.input_tokens + (getattr(a, "cache_creation_input_tokens", 0) or 0)
                                  + (getattr(a, "cache_read_input_tokens", 0) or 0))
            self.output_tokens += a.output_tokens
        self.cost += cost
        self.conn.execute(
            "INSERT INTO api_spend (at, step, entry_id, model, cost, pool, stage) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"), self.step, entry_id,
             model, cost, self.pool, self.stage))
        self.conn.commit()
        return cost

    def summary(self) -> str:
        text = (f"API calls: {self.calls} | input tokens: {self.input_tokens:,} | "
                f"output tokens: {self.output_tokens:,} | cost: ${self.cost:.2f} | "
                f"today so far: ${self.spent_today():.2f} of ${self.limit:.2f}")
        if self.cap is not None:
            text += (f" | stage {self.stage}: ${self.stage_spent():.2f} spent, "
                     f"${self.stage_reserved():.2f} reserved, cap ${self.cap:.2f}")
        if self.unpriced:
            text += (f" (no price for {', '.join(sorted(self.unpriced))}; "
                     "counted at the highest known rate)")
        return text


def stopped_message(step: str, exc: BudgetExceeded) -> str:
    """One line for the log. In GitHub Actions the ::warning:: prefix makes it show as a
    yellow warning on the run page."""
    prefix = "::warning title=Daily cost limit::" if os.environ.get("GITHUB_ACTIONS") else ""
    return f"{prefix}{step} STOPPED AT DAILY COST LIMIT: {exc}. The rest waits for tomorrow."
