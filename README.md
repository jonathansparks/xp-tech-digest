# XP Tech Digest

Collects examples of technology in physical experiences. See `CLAUDE.md` for the full brief.

Pipeline: ingest RSS feeds (`python -m xpdigest.ingest`), triage with Haiku (`python -m xpdigest.triage`), classify with Sonnet (`python -m xpdigest.classify`), then write the digest:

```powershell
python -m xpdigest.digest                      # last 7 days -> digests\<ISO week>.html
python -m xpdigest.digest --since 2026-01-01   # everything since a date
```

## Setup (once)

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
```

## Run

```powershell
.venv\Scripts\activate
python -m xpdigest.ingest
```

Run it again any time; only new articles are added.

## Test

```powershell
pytest
```

## Adding a source

Add a `[[feed]]` block to `feeds.toml` with a `name`, `url`, and `enabled = true`.

## Scheduled runs (GitHub Actions)

`.github/workflows/daily.yml` runs ingest, triage, classify and the health check every day
at 06:00 UTC, and on Sundays also writes the digest and publishes it to GitHub Pages.
`.github/workflows/probe.yml` is a manual network test (no API calls).

The database lives on the `data` branch as `xpdigest.sql` (SQL text). That copy is the
master. To refresh your local database from it:

```powershell
python -m xpdigest.sync pull
```

Your old local file is kept as `data\xpdigest.db.bak`. Don't run ingest, triage or
classify locally once the schedule is on: local changes are overwritten by the next pull.

Other commands:

```powershell
python -m xpdigest.health    # source health and API spend
python -m xpdigest.probe     # can this machine reach each source?
```

The daily cost limit is the repository variable `XPD_DAILY_LIMIT_USD` (default $1.00).
