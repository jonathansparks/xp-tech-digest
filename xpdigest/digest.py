"""Stage 3: write the weekly digest as one self-contained HTML page.

    python -m xpdigest.digest [--since YYYY-MM-DD] [--out PATH | --dir DIR] [--index]

Reads the database only; makes no API or web calls. Images are not downloaded: the page
points at each article's og:image URL and the browser loads it from the source site.
"""

import argparse
import html
import json
import sqlite3
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from xpdigest import db, rank

ROOT = Path(__file__).resolve().parent.parent
DIGESTS_DIR = ROOT / "digests"
FEEDS_FILE = ROOT / "feeds.toml"
PER_ARTICLE_CAP = 3  # cards one article may fill in a section; the rest fold into one line


# ---------- data ----------

def parse_ts(value: str) -> datetime:
    """ISO 8601 text -> timezone-aware datetime (UTC assumed when no offset is given)."""
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def entry_date(row) -> datetime:
    """When the entry counts as published: published_at, else first_seen_at."""
    return parse_ts(row["published_at"] or row["first_seen_at"])


def project_dict(row, entry) -> dict:
    """A projects row as the page uses it: JSON lists decoded, entry fields attached."""
    p = dict(row)
    p["technologies"] = json.loads(row["technologies"] or "[]")
    p["modality"] = json.loads(p.get("modality") or "[]")
    p.update(basis=entry["basis"], image_url=entry["image_url"], url=entry["url"],
             source=entry["source"], date=entry_date(entry))
    return p


def attach_related(conn: sqlite3.Connection, projects: list[dict]) -> None:
    """Set p["related"] on each project: same brand and venue in another article within 12
    months (rank.related), looked up across every entry, feed and backfill."""
    links = rank.related(rank.all_projects_for_related(conn, entry_date))
    for p in projects:
        p["related"] = links.get(p["id"], [])


def cap_per_article(ranked: list[dict], cap: int = PER_ARTICLE_CAP) -> list[dict]:
    """Keep at most cap projects per article, in rank order. The rest are attached to that
    article's highest-ranked card as p["more"], so a big roundup can't fill the section."""
    shown, first_card, count = [], {}, {}
    for p in ranked:
        eid = p["entry_id"]
        count[eid] = count.get(eid, 0) + 1
        if count[eid] <= cap:
            p["more"] = []
            shown.append(p)
            first_card.setdefault(eid, p)
        else:
            first_card[eid]["more"].append(p)
    return shown


def load(conn: sqlite3.Connection, since: datetime, until: datetime) -> dict:
    """Everything the page needs for feed entries dated in [since, until). Backfill
    entries (Stage 6) are old work and never appear in a weekly digest."""
    entries = [e for e in conn.execute(
        """SELECT e.*, t.verdict AS triage_verdict, a.basis, a.image_url
           FROM entries e
           LEFT JOIN triage t ON t.entry_id = e.id
           LEFT JOIN articles a ON a.entry_id = e.id
           WHERE e.origin = 'feed'""")
        if since <= entry_date(e) < until]
    by_id = {e["id"]: e for e in entries}

    projects = []
    if by_id:
        rows = conn.execute(
            f"SELECT * FROM projects WHERE entry_id IN ({','.join('?' * len(by_id))})",
            list(by_id)).fetchall()
        for r in rows:
            projects.append(project_dict(r, by_id[r["entry_id"]]))
        attach_related(conn, projects)

    median = rank.median_craft(conn)
    key = lambda p: rank.rank_key(p, median)  # noqa: E731
    top = cap_per_article(sorted(
        (p for p in projects if p["verdict"] == "yes" and p["basis"] == "full_text"), key=key))
    worth = cap_per_article(sorted(
        (p for p in projects if p["verdict"] == "maybe" and p["basis"] == "full_text"), key=key))

    lead_ids = {p["entry_id"] for p in projects
                if p["basis"] == "feed_summary" and p["verdict"] in ("yes", "maybe")}
    leads = sorted((by_id[i] for i in lead_ids), key=entry_date, reverse=True)

    yes_entries = {p["entry_id"] for p in projects if p["verdict"] == "yes"}
    health: dict[str, dict] = {}
    for e in entries:
        h = health.setdefault(e["source"], {"ingested": 0, "passed": 0, "yes": 0})
        h["ingested"] += 1
        h["passed"] += e["triage_verdict"] in ("yes", "maybe")
        h["yes"] += e["id"] in yes_entries

    return {"top": top, "worth": worth, "leads": leads, "health": health}


def disabled_sources(path: Path = FEEDS_FILE) -> set[str]:
    if not path.exists():
        return set()
    feeds = tomllib.loads(path.read_text(encoding="utf-8"))["feed"]
    return {f["name"] for f in feeds if not f.get("enabled", True)}


# ---------- html ----------

def esc(value) -> str:
    return html.escape(str(value), quote=True)


def safe_url(url) -> str | None:
    """Only http(s) links reach the page, so a bad feed value can't become a script link."""
    if url and str(url).lower().startswith(("http://", "https://")):
        return esc(url)
    return None


CSS = """
:root { --ink:#1a1a1a; --muted:#666; --line:#ddd; --chip:#f0f0f0; }
* { box-sizing: border-box; }
body { margin:0; font:16px/1.5 Georgia, "Times New Roman", serif; color:var(--ink); background:#fff; }
main { max-width:46rem; margin:0 auto; padding:1.5rem 1rem 4rem; }
h1 { font-size:1.8rem; margin:0 0 .25rem; }
h2 { font-size:1.3rem; margin:2.5rem 0 1rem; padding-bottom:.3rem; border-bottom:2px solid var(--ink); }
h3 { font-size:1.15rem; margin:0 0 .4rem; }
a { color:inherit; }
.meta, .empty, .credits { color:var(--muted); font-size:.9rem; }
nav a { margin-right:1rem; font-size:.9rem; }
.card { border:1px solid var(--line); border-radius:6px; padding:1rem; margin:0 0 1.25rem; }
.card img { display:block; width:100%; max-height:22rem; object-fit:cover; border-radius:4px; margin-bottom:.8rem; background:var(--chip); }
.credits { margin:.2rem 0 .6rem; }
.credits b { color:var(--ink); font-weight:normal; }
.chips { display:flex; flex-wrap:wrap; gap:.35rem; margin:.5rem 0; padding:0; list-style:none; }
.chips li { background:var(--chip); border-radius:999px; padding:.1rem .6rem; font:.8rem/1.6 system-ui, sans-serif; }
.scores { display:flex; flex-wrap:wrap; gap:.4rem 1rem; font:.85rem system-ui, sans-serif; margin:.5rem 0; }
.build, .more { font-size:.9rem; }
.more { border-top:1px solid var(--line); padding-top:.5rem; color:var(--muted); }
table { border-collapse:collapse; width:100%; font:.9rem system-ui, sans-serif; }
th, td { text-align:left; padding:.35rem .5rem; border-bottom:1px solid var(--line); }
td.n, th.n { text-align:right; }
.leads li { margin-bottom:.4rem; }
@media print {
  body { font-size:11pt; }
  nav { display:none; }
  .card { break-inside:avoid; border-color:#999; }
  .card img { max-height:12rem; }
  a[href]::after { content:" (" attr(href) ")"; font-size:.75em; color:var(--muted); word-break:break-all; }
}
"""


def render_card(p: dict) -> str:
    parts = ['<article class="card">']
    img = safe_url(p["image_url"])
    if img:
        parts.append(f'<img src="{img}" alt="" loading="lazy" referrerpolicy="no-referrer">')
    parts.append(f'<h3>{esc(p["title"] or "Untitled project")}</h3>')

    credits = [(label, p[key]) for label, key in (
        ("Brand", "brand"), ("Agency", "agency"), ("Fabricator", "fabricator"),
        ("Location", "location"), ("Year", "project_year"), ("Type", "experience_type"))
        if p.get(key)]
    if credits:
        parts.append('<p class="credits">' + " · ".join(
            f"{label}: <b>{esc(v)}</b>" for label, v in credits) + "</p>")

    if p["technologies"]:
        parts.append('<ul class="chips">' + "".join(
            f"<li>{esc(t)}</li>" for t in p["technologies"]) + "</ul>")
    tags = [("Modality", ", ".join(p.get("modality") or [])), ("Entity", p.get("entity_type")),
            ("Detail", p.get("source_detail"))]
    tags = [(label, v) for label, v in tags if v]
    if p.get("off_the_shelf"):
        tags.append(("Off the shelf", "yes"))
    if tags:
        parts.append('<p class="credits">' + " · ".join(
            f"{label}: <b>{esc(v)}</b>" for label, v in tags) + "</p>")

    scores = [(label, p[key]) for label, key in (
        ("Novelty", "novelty"), ("Integration", "integration"),
        ("Craft", "craft"), ("Participation", "participation"))]
    parts.append('<div class="scores">' + "".join(
        f"<span>{label} <b>{esc(v) if v is not None else '–'}</b></span>" for label, v in scores)
        + "</div>")

    parts.append(f'<p>{esc(p["summary"])}</p>')
    if p["build_notes"]:
        parts.append(f'<p class="build"><b>Build:</b> {esc(p["build_notes"])}</p>')

    link = safe_url(p["url"])
    more = p.get("more") or []
    if more:
        parts.append(f'<p class="more">+{len(more)} more from this article: '
                     + "; ".join(esc(m["title"] or "Untitled project") for m in more) + "</p>")
    related = p.get("related") or []
    if related:
        items = []
        for q in related[:3]:
            qlink = safe_url(q["url"])
            label = f'{esc(q["title"] or "Untitled project")} ({esc(q["source"])}, {q["date"]:%b %Y})'
            items.append(f'<a href="{qlink}">{label}</a>' if qlink else label)
        parts.append('<p class="more">Related (same brand and venue): ' + "; ".join(items) + "</p>")
    source = esc(p["source"])
    parts.append(f'<p class="meta">{p["date"]:%d %b %Y} · '
                 + (f'<a href="{link}">{source}</a>' if link else source) + "</p>")
    parts.append("</article>")
    return "\n".join(parts)


def _count(cards: list[dict]) -> int:
    """Projects in a section, folded ones included."""
    return sum(1 + len(p.get("more") or []) for p in cards)


def render(data: dict, since: datetime, until: datetime, week: str,
           disabled: set[str] | None = None) -> str:
    disabled = disabled or set()
    empty = '<p class="empty">Nothing this week.</p>'
    off = ' <span class="meta">(disabled)</span>'

    def cards(items):
        return "\n".join(render_card(p) for p in items) if items else empty

    if data["leads"]:
        lead_items = []
        for e in data["leads"]:
            link = safe_url(e["url"])
            title = esc(e["title"] or e["url"])
            lead_items.append("<li>" + (f'<a href="{link}">{title}</a>' if link else title)
                              + f' <span class="meta">— {esc(e["source"])}</span></li>')
        leads = '<ul class="leads">' + "".join(lead_items) + "</ul>"
    else:
        leads = empty

    if data["health"]:
        rows = "".join(
            f"<tr><td>{esc(src)}{off if src in disabled else ''}</td>"
            f'<td class="n">{h["ingested"]}</td><td class="n">{h["passed"]}</td>'
            f'<td class="n">{h["yes"]}</td></tr>'
            for src, h in sorted(data["health"].items()))
        health = ('<table><thead><tr><th>Source</th><th class="n">Ingested</th>'
                  '<th class="n">Passed triage</th><th class="n">Confirmed yes</th></tr></thead>'
                  f"<tbody>{rows}</tbody></table>")
    else:
        health = empty

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>XP Tech Digest {esc(week)}</title>
<style>{CSS}</style>
</head>
<body>
<main>
<h1>XP Tech Digest {esc(week)}</h1>
<p class="meta">Articles dated {since:%d %b %Y} to {until:%d %b %Y}.
{_count(data["top"])} top projects, {_count(data["worth"])} worth a look, {len(data["leads"])} leads.
At most {PER_ARTICLE_CAP} cards per article in each section; the rest are listed on its first card.</p>
<nav><a href="#top">Top projects</a><a href="#worth">Worth a look</a><a href="#leads">Leads</a><a href="#health">Source health</a></nav>

<h2 id="top">Top projects</h2>
<p class="meta">Read in full, verdict yes. Ranked by novelty + integration + participation; craft breaks ties.</p>
{cards(data["top"])}

<h2 id="worth">Worth a look</h2>
<p class="meta">Read in full, but the article doesn't say enough to confirm the technology.</p>
{cards(data["worth"])}

<h2 id="leads">Leads</h2>
<p class="meta">Classified from the feed summary only (the article couldn't be read), so not scored. Follow up by hand.</p>
{leads}

<h2 id="health">Source health</h2>
{health}
</main>
</body>
</html>
"""


# ---------- command ----------

def iso_week(dt: datetime) -> str:
    year, week, _ = dt.isocalendar()
    return f"{year}-W{week:02d}"


INDEX_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>XP Tech Digest</title>
<style>
body {{ font: 16px/1.5 system-ui, sans-serif; max-width: 40rem; margin: 2rem auto; padding: 0 1rem; color: #1a1a1a; }}
h1 {{ font-size: 1.6rem; margin-bottom: .25rem; }}
p {{ color: #555; margin-top: 0; }}
ul {{ list-style: none; padding: 0; }}
li {{ padding: .5rem 0; border-bottom: 1px solid #e5e5e5; }}
a {{ color: #0b5cad; }}
</style>
</head>
<body>
<h1>XP Tech Digest</h1>
<p>Weekly digest of technology in physical experiences. Newest first.</p>
<p><a href="archive.html">Archive of all projects</a>: search and filter every project since December 2024.</p>
<ul>
{items}
</ul>
</body>
</html>
"""


def write_index(folder: Path) -> Path:
    """Write index.html in folder, linking every weekly digest page found there, newest
    first. Used for the GitHub Pages archive."""
    weeks = sorted((p for p in folder.glob("*-W*.html")), key=lambda p: p.stem, reverse=True)
    items = "\n".join(f'<li><a href="{html.escape(p.name)}">Week {html.escape(p.stem)}</a></li>'
                      for p in weeks) or "<li>No digests yet.</li>"
    out = folder / "index.html"
    out.write_text(INDEX_PAGE.format(items=items), encoding="utf-8")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Write the digest as one HTML page.")
    parser.add_argument("--since", help="first day to include, YYYY-MM-DD (default: 7 days ago)")
    parser.add_argument("--out", help="output file (default: digests/<ISO week>.html)")
    parser.add_argument("--dir", help="write <ISO week>.html into this folder instead of digests/")
    parser.add_argument("--index", action="store_true",
                        help="also write index.html listing every digest in the output folder")
    args = parser.parse_args()

    until = datetime.now(timezone.utc)
    since = (datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
             if args.since else until - timedelta(days=7))
    week = iso_week(until)

    conn = db.connect()
    data = load(conn, since, until)
    page = render(data, since, until, week, disabled_sources())

    out = Path(args.out) if args.out else Path(args.dir or DIGESTS_DIR) / f"{week}.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page, encoding="utf-8")
    print(f"Top projects: {_count(data['top'])} ({len(data['top'])} cards), "
          f"worth a look: {_count(data['worth'])} ({len(data['worth'])} cards), "
          f"leads: {len(data['leads'])}, sources: {len(data['health'])}")
    print(f"Wrote {out.resolve()}")
    if args.index:
        print(f"Wrote {write_index(out.parent).resolve()}")


if __name__ == "__main__":
    main()
