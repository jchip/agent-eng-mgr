"""Offline v7 to v6 conversion. Read a copy and publish a separate new file."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from domain.errors import No
from . import state


def check(db):
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
        raise No("database integrity check failed")


def restore_v6(db):
    """Caller owns an exclusive transaction on a disposable copy."""
    if not db.in_transaction or db.execute("PRAGMA user_version").fetchone()[0] != 7:
        raise No("expected a version 7 copy in a transaction")
    if db.execute("SELECT count(*) FROM engine_state").fetchone()[0] != 1:
        raise No("missing engine state")
    raw = state.export(db)
    db.execute("CREATE TABLE loop (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.executemany("INSERT INTO loop VALUES (?,?)", raw.items())
    for spec in state.RECORDS.values():
        db.execute(f"DROP TABLE {spec.table}")
    db.execute("DROP TABLE engine_state")
    db.execute("DROP TABLE state_extension")
    db.execute("PRAGMA user_version = 6")


def rollback(source, target):
    if target.exists():
        raise No("destination already exists")
    with TemporaryDirectory(dir=target.parent) as tmp:
        copy = Path(tmp, "restored.db")
        with closing(sqlite3.connect(copy)) as db:
            with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as original:
                original.backup(db)
            check(db)
            with db:
                db.execute("BEGIN EXCLUSIVE")
                restore_v6(db)
                check(db)
        os.link(copy, target)  # Atomic publication, including a concurrent destination check.


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    try:
        rollback(args.source, args.target)
    except (No, OSError, sqlite3.Error, ValueError) as error:
        parser.error(str(error))
