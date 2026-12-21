"""Prompt v6 ranking and related entries, computed in code (never by the model).

Rank score = novelty x 2 + integration x 2 + craft + participation, minus 3 when the core
technology is off the shelf. A project with no craft score takes the median craft of all
scored projects. Ties go to the higher craft score (missing craft lowest), then to the
newest article. Used by the digest and the review page.

Related entries: two projects from different articles, with the same brand and the same
venue, dated within 12 months of each other. Both are kept; each card links to the other.
"""

import re
import sqlite3
import statistics
from datetime import datetime, timedelta

OFF_THE_SHELF_PENALTY = 3
RELATED_WINDOW = timedelta(days=365)


def median_craft(conn: sqlite3.Connection) -> float:
    """Median craft of every yes/maybe project that has a craft score; 3 if there are none."""
    values = [r[0] for r in conn.execute(
        "SELECT craft FROM projects WHERE craft IS NOT NULL AND verdict IN ('yes', 'maybe')")]
    return float(statistics.median(values)) if values else 3.0


def rank_score(p: dict, median: float) -> float:
    craft = p["craft"] if p["craft"] is not None else median
    score = 2 * (p["novelty"] or 0) + 2 * (p["integration"] or 0) + craft + (p["participation"] or 0)
    if p.get("off_the_shelf"):
        score -= OFF_THE_SHELF_PENALTY
    return score


def rank_key(p: dict, median: float) -> tuple:
    """Sort key, best first."""
    return (-rank_score(p, median), -(p["craft"] or 0), -p["date"].timestamp())


# ---- related entries ----------------------------------------------------------------------

def _brands(brand: str | None) -> set[str]:
    """'göt2b (Henkel)' and 'göt2b' both give {'göt2b'}; 'Cash App; Square' gives two."""
    if not brand:
        return set()
    out = set()
    for part in re.split(r"[;,/]| x | and | & ", re.sub(r"\([^)]*\)", "", brand.lower())):
        key = re.sub(r"[^\w]", "", part)
        if key:
            out.add(key)
    return out


def _venue(venue: str | None) -> str:
    if not venue:
        return ""
    v = re.sub(r"^the ", "", venue.lower().strip())
    return re.sub(r"[^\w]", "", v)


def related(projects: list[dict]) -> dict[int, list[dict]]:
    """projects: dicts with id, entry_id, brand, venue, date (datetime), verdict.
    Returns {project id: [related projects]}, nearest in time first."""
    keyed = [(p, _brands(p.get("brand")), _venue(p.get("venue"))) for p in projects
             if p.get("verdict") in ("yes", "maybe")]
    keyed = [k for k in keyed if k[1] and k[2]]
    by_venue: dict[str, list] = {}
    for k in keyed:
        by_venue.setdefault(k[2], []).append(k)
    links: dict[int, list[dict]] = {}
    for group in by_venue.values():
        for i, (a, ba, _) in enumerate(group):
            for b, bb, _ in group[i + 1:]:
                if (a["entry_id"] != b["entry_id"] and ba & bb
                        and abs(a["date"] - b["date"]) <= RELATED_WINDOW):
                    links.setdefault(a["id"], []).append(b)
                    links.setdefault(b["id"], []).append(a)
    for pid, items in links.items():
        here = next(p for p, _, _ in keyed if p["id"] == pid)["date"]
        # one link per other article, nearest in time first
        seen, unique = set(), []
        for q in sorted(items, key=lambda q: abs(q["date"] - here)):
            if q["entry_id"] not in seen:
                seen.add(q["entry_id"])
                unique.append(q)
        links[pid] = unique
    return links


def all_projects_for_related(conn: sqlite3.Connection, entry_date) -> list[dict]:
    """Every yes/maybe project with brand and venue, from feed and backfill alike, with the
    fields a related link needs."""
    rows = conn.execute(
        """SELECT p.id, p.entry_id, p.title, p.brand, p.venue, p.verdict,
                  e.url, e.source, e.published_at, e.first_seen_at
           FROM projects p JOIN entries e ON e.id = p.entry_id
           WHERE p.verdict IN ('yes', 'maybe') AND p.brand IS NOT NULL AND p.venue IS NOT NULL""")
    out = []
    for r in rows:
        d = dict(r)
        d["date"] = entry_date(r)
        out.append(d)
    return out
