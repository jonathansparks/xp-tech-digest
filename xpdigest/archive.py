"""Stage 7: archive browser, one self-contained HTML page of every yes/maybe project.

    python -m xpdigest.archive [--out PATH]

Reads the database only; makes no API or web calls. Covers feed and backfill entries read
in full (basis full_text). Summary-only entries stay out: they are leads, never ranked
alongside projects read in full (CLAUDE.md rule).

The projects are embedded in the page as JSON; a small inline script does the search,
filters, sorting and tag counts in the browser. Ranking is done here, in Python, with
rank.rank_key, so the page only sorts by the position it is given.
"""

import argparse
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from xpdigest import db, rank
from xpdigest.digest import CSS, DIGESTS_DIR, attach_related, project_dict

ARCHIVE_NAME = "archive.html"


def _http(url):
    return url if url and str(url).lower().startswith(("http://", "https://")) else None


def load(conn: sqlite3.Connection) -> list[dict]:
    """Every yes/maybe full-text project, feed and backfill, best rank first, as the
    plain dicts the page's JSON holds."""
    entries = {e["id"]: e for e in conn.execute(
        """SELECT e.*, a.basis, a.image_url FROM entries e
           JOIN articles a ON a.entry_id = e.id WHERE a.basis = 'full_text'""")}
    projects = [project_dict(r, entries[r["entry_id"]]) for r in conn.execute(
        "SELECT * FROM projects WHERE verdict IN ('yes', 'maybe')")
        if r["entry_id"] in entries]
    attach_related(conn, projects)
    median = rank.median_craft(conn)
    projects.sort(key=lambda p: rank.rank_key(p, median))

    out = []
    for pos, p in enumerate(projects, 1):
        year, fallback = p["project_year"], False
        if year is None:
            year, fallback = p["date"].year, True
        out.append({
            "rank": pos, "title": p["title"] or "Untitled project", "verdict": p["verdict"],
            "date": p["date"].strftime("%Y-%m-%d"), "ts": int(p["date"].timestamp()),
            "year": year, "yearFallback": fallback,
            "brand": p["brand"], "agency": p["agency"], "fabricator": p["fabricator"],
            "location": p["location"], "venue": p.get("venue"),
            "type": p["experience_type"], "entity": p.get("entity_type"),
            "modality": p["modality"], "tech": p["technologies"],
            "ots": bool(p.get("off_the_shelf")), "detail": p.get("source_detail"),
            "n": p["novelty"], "i": p["integration"], "c": p["craft"], "p": p["participation"],
            "score": rank.rank_score(p, median),
            "summary": p["summary"], "build": p["build_notes"],
            "url": _http(p["url"]), "image": _http(p["image_url"]), "source": p["source"],
            "related": [{"title": q["title"] or "Untitled project", "url": _http(q["url"]),
                         "source": q["source"], "date": q["date"].strftime("%b %Y")}
                        for q in p.get("related", [])[:3]],
        })
    return out


def embed_json(data) -> str:
    """JSON safe inside a <script> element: '<' is escaped, so '</script>' in a summary
    can't end the element early. Also escapes the two JS line separators."""
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return (text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


ARCHIVE_CSS = """
main { max-width:52rem; }
.controls { position:sticky; top:0; background:#fff; padding:.6rem 0; border-bottom:1px solid var(--line); z-index:1;
  display:grid; grid-template-columns:repeat(auto-fill, minmax(10.5rem, 1fr)); gap:.4rem .6rem; font:.85rem system-ui, sans-serif; }
.controls input[type=search] { grid-column:1 / -1; font:1rem system-ui, sans-serif; padding:.45rem .6rem; border:1px solid #bbb; border-radius:4px; width:100%; }
.controls label { display:flex; flex-direction:column; gap:.15rem; color:var(--muted); }
.controls label.check { flex-direction:row; align-items:center; gap:.4rem; color:var(--ink); }
.controls select { font:.9rem system-ui, sans-serif; padding:.25rem; }
#count { font:.9rem system-ui, sans-serif; margin:.8rem 0; }
details.freq { font:.85rem system-ui, sans-serif; margin:.5rem 0 1rem; }
details.freq summary { cursor:pointer; font-weight:600; }
.freq h4 { margin:.7rem 0 .3rem; font-size:.85rem; }
.freq button { border:0; background:var(--chip); border-radius:999px; padding:.1rem .6rem; margin:0 .3rem .35rem 0; font:.8rem/1.6 system-ui, sans-serif; cursor:pointer; }
.freq button:hover { background:#ddd; }
.freq button span { color:var(--muted); margin-left:.25rem; }
.rankno { color:var(--muted); font:.8rem system-ui, sans-serif; float:right; }
@media (max-width:40rem) { .controls { position:static; grid-template-columns:1fr 1fr; } }
#more { display:block; margin:1rem auto; font:1rem system-ui, sans-serif; padding:.5rem 1.2rem; cursor:pointer; }
"""

SCRIPT = r"""
(function () {
  var DATA = JSON.parse(document.getElementById('data').textContent);
  var PAGE = 60, shown = PAGE;
  var $ = function (id) { return document.getElementById(id); };
  var ctl = { q: $('q'), sort: $('sort'), verdict: $('verdict'), modality: $('modality'),
              entity: $('entity'), type: $('type'), year: $('year'), ots: $('ots') };

  DATA.forEach(function (p) {
    p.hay = [p.title, p.summary, (p.tech || []).join(' '), p.brand, p.agency, p.build]
      .filter(Boolean).join(' \u0001 ').toLowerCase();
  });

  function fill(sel, values, label) {
    values.forEach(function (v) {
      var o = document.createElement('option'); o.value = v; o.textContent = label ? label(v) : v;
      sel.appendChild(o);
    });
  }
  function uniq(fn) {
    var s = {}; DATA.forEach(function (p) { [].concat(fn(p)).forEach(function (v) { if (v != null && v !== '') s[v] = 1; }); });
    return Object.keys(s);
  }
  fill(ctl.modality, uniq(function (p) { return p.modality; }).sort());
  fill(ctl.entity, uniq(function (p) { return p.entity; }).sort());
  fill(ctl.type, uniq(function (p) { return p.type; }).sort());
  fill(ctl.year, uniq(function (p) { return String(p.year); }).sort().reverse());

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function pairs(cls, items) {
    var para = el('p', cls), first = true;
    items.forEach(function (it) {
      if (it[1] == null || it[1] === '' || it[1] === false) return;
      if (!first) para.appendChild(document.createTextNode(' · '));
      first = false;
      para.appendChild(document.createTextNode(it[0] + ': '));
      para.appendChild(el('b', null, String(it[1])));
    });
    return first ? null : para;
  }
  function link(url, text) {
    if (!url) return document.createTextNode(text);
    var a = el('a', null, text); a.href = url; return a;
  }

  function card(p) {
    var c = el('article', 'card');
    if (p.image) {
      var img = el('img'); img.src = p.image; img.alt = ''; img.loading = 'lazy';
      img.referrerPolicy = 'no-referrer'; c.appendChild(img);
    }
    var h = el('h3', null, p.title);
    h.appendChild(el('span', 'rankno', '#' + p.rank + ' · ' + p.verdict));
    c.appendChild(h);
    var year = p.yearFallback ? p.year + '* (article year)' : p.year;
    var credits = pairs('credits', [['Brand', p.brand], ['Agency', p.agency], ['Fabricator', p.fabricator],
                                    ['Location', p.location], ['Venue', p.venue], ['Year', year], ['Type', p.type]]);
    if (credits) c.appendChild(credits);
    if (p.tech && p.tech.length) {
      var ul = el('ul', 'chips');
      p.tech.forEach(function (t) { ul.appendChild(el('li', null, t)); });
      c.appendChild(ul);
    }
    var tags = pairs('credits', [['Modality', (p.modality || []).join(', ')], ['Entity', p.entity],
                                 ['Detail', p.detail], ['Off the shelf', p.ots ? 'yes' : null]]);
    if (tags) c.appendChild(tags);
    var sc = el('div', 'scores');
    [['Novelty', p.n], ['Integration', p.i], ['Craft', p.c], ['Participation', p.p], ['Rank score', p.score]]
      .forEach(function (s) {
        var sp = el('span', null, s[0] + ' ');
        sp.appendChild(el('b', null, s[1] == null ? '–' : String(s[1])));
        sc.appendChild(sp);
      });
    c.appendChild(sc);
    c.appendChild(el('p', null, p.summary));
    if (p.build) {
      var b = el('p', 'build'); b.appendChild(el('b', null, 'Build: '));
      b.appendChild(document.createTextNode(p.build)); c.appendChild(b);
    }
    if (p.related && p.related.length) {
      var r = el('p', 'more', 'Related (same brand and venue): ');
      p.related.forEach(function (q, k) {
        if (k) r.appendChild(document.createTextNode('; '));
        r.appendChild(link(q.url, q.title + ' (' + q.source + ', ' + q.date + ')'));
      });
      c.appendChild(r);
    }
    var m = el('p', 'meta', p.date + ' · ');
    m.appendChild(link(p.url, p.source));
    c.appendChild(m);
    return c;
  }

  function matches() {
    var words = ctl.q.value.toLowerCase().split(/\s+/).filter(Boolean);
    var v = ctl.verdict.value, mo = ctl.modality.value, en = ctl.entity.value,
        ty = ctl.type.value, yr = ctl.year.value, hideOts = ctl.ots.checked;
    var list = DATA.filter(function (p) {
      if (v && p.verdict !== v) return false;
      if (mo && (p.modality || []).indexOf(mo) < 0) return false;
      if (en && p.entity !== en) return false;
      if (ty && p.type !== ty) return false;
      if (yr && String(p.year) !== yr) return false;
      if (hideOts && p.ots) return false;
      for (var k = 0; k < words.length; k++) if (p.hay.indexOf(words[k]) < 0) return false;
      return true;
    });
    if (ctl.sort.value === 'newest') list.sort(function (a, b) { return b.ts - a.ts || a.rank - b.rank; });
    else list.sort(function (a, b) { return a.rank - b.rank; });
    return list;
  }

  function freq(list, fn, max) {
    var c = {};
    list.forEach(function (p) { (fn(p) || []).forEach(function (t) { c[t] = (c[t] || 0) + 1; }); });
    return Object.keys(c).sort(function (a, b) { return c[b] - c[a] || (a < b ? -1 : 1); })
      .slice(0, max).map(function (k) { return [k, c[k]]; });
  }
  function freqButtons(box, items, onClick) {
    box.textContent = '';
    if (!items.length) { box.appendChild(el('span', 'meta', 'None.')); return; }
    items.forEach(function (it) {
      var b = el('button', null, it[0]); b.type = 'button';
      b.appendChild(el('span', null, String(it[1])));
      b.addEventListener('click', function () { onClick(it[0]); });
      box.appendChild(b);
    });
  }

  function draw() {
    var list = matches(), out = $('cards');
    var yes = list.filter(function (p) { return p.verdict === 'yes'; }).length;
    $('count').textContent = list.length + ' projects (' + yes + ' yes, ' + (list.length - yes) +
      ' maybe) of ' + DATA.length + '. Showing ' + Math.min(shown, list.length) + '.';
    out.textContent = '';
    list.slice(0, shown).forEach(function (p) { out.appendChild(card(p)); });
    $('more').hidden = list.length <= shown;
    freqButtons($('freq-tech'), freq(list, function (p) { return p.tech; }, 30), function (t) {
      ctl.q.value = t; reset();
    });
    freqButtons($('freq-mod'), freq(list, function (p) { return p.modality; }, 99), function (m) {
      ctl.modality.value = m; reset();
    });
  }
  function reset() { shown = PAGE; draw(); }

  Object.keys(ctl).forEach(function (k) {
    ctl[k].addEventListener(k === 'q' ? 'input' : 'change', reset);
  });
  $('more').addEventListener('click', function () { shown += PAGE; draw(); });
  $('clear').addEventListener('click', function () {
    ctl.q.value = ''; ['verdict', 'modality', 'entity', 'type', 'year'].forEach(function (k) { ctl[k].value = ''; });
    ctl.sort.value = 'rank'; ctl.ots.checked = false; reset();
  });
  draw();
})();
"""


def render(projects: list[dict], generated: datetime) -> str:
    yes = sum(p["verdict"] == "yes" for p in projects)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>XP Tech Digest archive</title>
<style>{CSS}{ARCHIVE_CSS}</style>
</head>
<body>
<main>
<h1>XP Tech Digest archive</h1>
<p class="meta">Every project read in full with verdict yes or maybe, from the feeds and the
backfill: {len(projects)} projects ({yes} yes). Updated {generated:%d %b %Y}.
Rank = novelty ×2 + integration ×2 + craft + participation, −3 when off the shelf.
Year marked * is the article's year (the text gives none). <a href="index.html">Weekly digests</a></p>
<noscript><p>This page needs JavaScript for search and filters.</p></noscript>

<div class="controls">
<input type="search" id="q" placeholder="Search title, summary, technologies, brand, agency, build notes" aria-label="Search">
<label>Sort<select id="sort"><option value="rank">Rank</option><option value="newest">Newest first</option></select></label>
<label>Verdict<select id="verdict"><option value="">Yes and maybe</option><option value="yes">Yes</option><option value="maybe">Maybe</option></select></label>
<label>Modality<select id="modality"><option value="">All</option></select></label>
<label>Entity type<select id="entity"><option value="">All</option></select></label>
<label>Experience type<select id="type"><option value="">All</option></select></label>
<label>Year<select id="year"><option value="">All</option></select></label>
<label class="check"><input type="checkbox" id="ots"> Hide off-the-shelf</label>
<label class="check"><button type="button" id="clear">Clear all</button></label>
</div>

<details class="freq" open>
<summary>Most common in the current results</summary>
<h4>Technologies (top 30; click to search)</h4>
<div id="freq-tech"></div>
<h4>Modalities (click to filter)</h4>
<div id="freq-mod"></div>
</details>

<p id="count"></p>
<div id="cards"></div>
<button type="button" id="more" hidden>Show more</button>
</main>
<script type="application/json" id="data">{embed_json(projects)}</script>
<script>{SCRIPT}</script>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Write the archive of all projects as one HTML page.")
    parser.add_argument("--out", help=f"output file (default: digests/{ARCHIVE_NAME})")
    parser.add_argument("--db", help="database file (default: the project database)")
    args = parser.parse_args()

    conn = db.connect(args.db) if args.db else db.connect()
    projects = load(conn)
    out = Path(args.out) if args.out else DIGESTS_DIR / ARCHIVE_NAME
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(projects, datetime.now(timezone.utc)), encoding="utf-8")
    yes = sum(p["verdict"] == "yes" for p in projects)
    print(f"Archive: {len(projects)} projects ({yes} yes, {len(projects) - yes} maybe)")
    print(f"Wrote {out.resolve()}")


if __name__ == "__main__":
    main()
