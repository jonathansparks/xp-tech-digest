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
