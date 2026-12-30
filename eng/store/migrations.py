"""Initial schema and forward migrations, always inside the caller's transaction."""
import json
from domain.errors import No
from . import state

VERSION = 7
# Base schema through v6. Fresh and existing teams take the same final step.
SCHEMA = """
CREATE TABLE task (
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL, priority INTEGER NOT NULL, level TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('READY','RUNNING','WAITS','RED','DONE','DROPPED')),
  member TEXT, job TEXT NOT NULL DEFAULT '', done_when TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
  hold TEXT NOT NULL DEFAULT '', needs_look INTEGER NOT NULL DEFAULT 0, side INTEGER NOT NULL DEFAULT 0,
  minutes INTEGER, not_before REAL, due REAL, changed REAL NOT NULL, look_level TEXT NOT NULL DEFAULT '', continues INTEGER,
  CHECK (state <> 'RUNNING' OR member IS NOT NULL), CHECK (hold = '' OR state = 'WAITS'));
CREATE TABLE task_after (task INTEGER NOT NULL REFERENCES task, after INTEGER NOT NULL REFERENCES task,
  PRIMARY KEY (task, after));
CREATE TABLE task_looks_at (task INTEGER NOT NULL REFERENCES task, other INTEGER NOT NULL REFERENCES task,
  PRIMARY KEY (task, other));
CREATE VIEW needs AS SELECT task, after FROM task_after UNION SELECT task, other FROM task_looks_at;
CREATE TABLE task_machine (task INTEGER NOT NULL REFERENCES task, machine TEXT NOT NULL, PRIMARY KEY (task, machine));
CREATE TABLE task_who (task INTEGER NOT NULL REFERENCES task, who TEXT NOT NULL,
  what TEXT NOT NULL CHECK (what IN ('only','never','look_by')), PRIMARY KEY (task, who, what));
CREATE TABLE worked_on (task INTEGER NOT NULL REFERENCES task, member TEXT NOT NULL, PRIMARY KEY (task, member));
CREATE TABLE report (id INTEGER PRIMARY KEY, at REAL NOT NULL, task INTEGER NOT NULL REFERENCES task,
  state TEXT NOT NULL, member TEXT NOT NULL, line TEXT NOT NULL, file TEXT NOT NULL);
CREATE TABLE log (id INTEGER PRIMARY KEY, at REAL NOT NULL, who TEXT NOT NULL, task INTEGER, act TEXT NOT NULL);
CREATE TABLE message (id INTEGER PRIMARY KEY, member TEXT NOT NULL, text TEXT NOT NULL);
CREATE TABLE old_name (name TEXT NOT NULL, member TEXT NOT NULL, PRIMARY KEY (name, member));
CREATE TABLE loop (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE notice (id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, at REAL NOT NULL,
  mark TEXT NOT NULL CHECK (mark IN ('ACT','NOW','LATER')),
  member TEXT, task INTEGER, text TEXT NOT NULL, helper TEXT NOT NULL, told REAL, types TEXT, typed REAL);
"""
UPGRADE = {             # from this version to the next one
    1: ["CREATE TABLE message (id INTEGER PRIMARY KEY, member TEXT NOT NULL, text TEXT NOT NULL)"],
    2: ["ALTER TABLE notice ADD COLUMN types TEXT", "ALTER TABLE notice ADD COLUMN typed REAL",
        "UPDATE notice SET told = at WHERE mark = 'ACT' AND told IS NULL"],
    3: ["CREATE TABLE old_name (name TEXT NOT NULL, member TEXT NOT NULL, PRIMARY KEY (name, member))"],
    4: ["ALTER TABLE task ADD COLUMN look_level TEXT NOT NULL DEFAULT ''"],
    5: ["ALTER TABLE task ADD COLUMN continues INTEGER"],
}
MACHINE_USE = """(
  machine TEXT PRIMARY KEY, team TEXT NOT NULL, project TEXT NOT NULL, task INTEGER NOT NULL, until REAL)"""

JOB_USE = """(machine TEXT PRIMARY KEY, team TEXT NOT NULL, project TEXT NOT NULL,
              job INTEGER NOT NULL, until REAL)"""


def shared_schema(db):
    """Older clients use INSERT OR REPLACE and cannot see job leases.
    Enforce exclusion in the shared file, including for those clients.
    """
    db.execute("CREATE TABLE IF NOT EXISTS use.machine_use " + MACHINE_USE)
    db.execute("CREATE TABLE IF NOT EXISTS use.job_machine_use " + JOB_USE)
    for target, other in (("machine_use", "job_machine_use"), ("job_machine_use", "machine_use")):
        for event in ("INSERT", "UPDATE"):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS use.{target}_guard_{event}
                           BEFORE {event} ON {target}
                           WHEN EXISTS (SELECT 1 FROM {other} WHERE machine = NEW.machine)
                           BEGIN SELECT RAISE(ABORT, 'machine already leased'); END""")


def migrate_state(db):
    """Cut over in the existing write transaction. Verify before retiring the source."""
    if not db.in_transaction:
        raise No("state migration requires a transaction")
    old = dict(db.execute("SELECT name, value FROM main.loop"))
    if len(old) != db.execute("SELECT count(*) FROM main.loop").fetchone()[0]:
        raise No("duplicate legacy state keys")
    state.create(db)
    for name, raw in old.items():
        state.write_raw(db, name, raw)
    new = state.export(db)
    if old.keys() != new.keys() or any(old[k] != new[k] and json.loads(old[k]) != json.loads(new[k]) for k in old):
        raise No("state migration did not round-trip")
    db.execute("DROP TABLE main.loop")
    db.execute("PRAGMA main.user_version = 7")


def upgrade(db, d):
    shared_schema(db)
    version = db.execute("PRAGMA main.user_version").fetchone()[0]
    if not db.execute("SELECT 1 FROM main.sqlite_master").fetchone():
        for one in SCHEMA.split(";")[:-1]:
            db.execute(one)
        version = 6
    while version in UPGRADE:
        for one in UPGRADE[version]:
            db.execute(one)
        version += 1
        db.execute(f"PRAGMA main.user_version = {version}")
    if version == 6:
        migrate_state(db)
    elif version != VERSION:
        raise No(f"{d}/eng.db has version {version}, this eng needs {VERSION}")
