"""Move the database to and from its text copy on the data branch (Stage 5).

    python -m xpdigest.sync export PATH    # database -> SQL text file
    python -m xpdigest.sync restore PATH   # SQL text file -> database (replaces it)
    python -m xpdigest.sync pull           # fetch the data branch from GitHub and restore

The database is kept on GitHub as SQL text (xpdigest.sql on the data branch) rather than
as the binary .db file: git stores only the lines that changed, so a daily commit costs
the new rows instead of a full copy, and every past day can be restored.

Once GitHub Actions runs the pipeline, the copy on the data branch is the master. Use
`pull` to refresh your local database; local runs that write to it would drift from the
master and are overwritten by the next pull (the old file is kept as xpdigest.db.bak).
"""

import argparse
import os
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from xpdigest import db

DATA_BRANCH = "data"
SQL_NAME = "xpdigest.sql"


class ShrinkRefused(Exception):
    """The new export has fewer entries than the file it would replace."""


def _entry_count(lines) -> int:
    return sum(1 for line in lines if line.startswith('INSERT INTO "entries"'))


def export(db_path: Path | str, sql_path: Path | str) -> None:
    """Write the whole database as SQL text. The same database always gives the same text.
    Entries are never deleted by the pipeline, so an export with fewer entries than the
    existing file means something went wrong (for example an empty database after a failed
    restore); it is refused rather than allowed to wipe the saved copy."""
    conn = sqlite3.connect(db_path)
    try:
        lines = list(conn.iterdump())
    finally:
        conn.close()
    sql_path = Path(sql_path)
    if sql_path.exists():
        before = _entry_count(sql_path.read_text(encoding="utf-8").splitlines())
        after = _entry_count(lines)
        if after < before:
            raise ShrinkRefused(f"new export has {after} entries, {sql_path} has {before}; "
                                "not overwriting")
    tmp = Path(str(sql_path) + ".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, sql_path)  # never leave a half-written file in place


def restore_text(sql_text: str, db_path: Path | str) -> None:
    """Build a database from SQL text in a temp file, then swap it in. If anything fails,
    the existing database is left untouched."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(suffix=".db", dir=db_path.parent)
    os.close(fd)
    try:
        conn = sqlite3.connect(tmp)
        try:
            conn.executescript(sql_text)
        finally:
            conn.close()  # Windows can't delete a file that is still open
        conn = db.connect(tmp)  # applies any tables or columns added since the export
        conn.close()
        os.replace(tmp, db_path)
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise


def restore(sql_path: Path | str, db_path: Path | str) -> None:
    restore_text(Path(sql_path).read_text(encoding="utf-8"), db_path)


def pull(db_path: Path | str = db.DEFAULT_DB) -> None:
    subprocess.run(["git", "fetch", "origin", DATA_BRANCH], check=True)
    sql_text = subprocess.run(["git", "show", f"origin/{DATA_BRANCH}:{SQL_NAME}"], check=True,
                              capture_output=True, text=True, encoding="utf-8").stdout
    db_path = Path(db_path)
    if db_path.exists():
        shutil.copy2(db_path, str(db_path) + ".bak")
    restore_text(sql_text, db_path)
    print(f"Restored {db_path} from origin/{DATA_BRANCH}:{SQL_NAME}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Copy the database to or from SQL text.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("export", "restore"):
        p = sub.add_parser(name)
        p.add_argument("sql_path")
        p.add_argument("--db", default=str(db.DEFAULT_DB))
    sub.add_parser("pull").add_argument("--db", default=str(db.DEFAULT_DB))
    args = parser.parse_args()

    if args.command == "export":
        export(args.db, args.sql_path)
        print(f"Exported {args.db} -> {args.sql_path}")
    elif args.command == "restore":
        restore(args.sql_path, args.db)
        print(f"Restored {args.db} from {args.sql_path}")
    else:
        pull(args.db)


if __name__ == "__main__":
    main()
