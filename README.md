# XP Tech Digest

Collects examples of technology in physical experiences. See `CLAUDE.md` for the full brief.

**Stage 1 (current):** pull RSS feeds listed in `feeds.toml` into a SQLite database (`data/xpdigest.db`), skipping URLs already stored.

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
