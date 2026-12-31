"""Team location, transactions and read-only copies."""
import os, sqlite3, subprocess, time
from contextlib import closing, contextmanager
from pathlib import Path

from domain.errors import No
from . import assignment, reviews
from .migrations import VERSION, MACHINE_USE, JOB_USE, upgrade, migrate_state
from . import state

DatabaseError = sqlite3.Error


def folder():
    """Where the team lives. Every worktree of a repo has the folder of the main checkout."""
    if os.environ.get("ENG_DIR"):
        return os.path.realpath(os.environ["ENG_DIR"])

    def git(what):
        return subprocess.run(["git", "rev-parse", what], capture_output=True, text=True, timeout=10).stdout.strip()
    common = git("--git-common-dir")
    if not common:
        raise No("no team: this is no git repo. Use --dir or $ENG_DIR")
    common = os.path.realpath(common)
    top = os.path.dirname(common) if os.path.basename(common) == ".git" else git("--show-toplevel")
    return os.path.join(os.path.realpath(top), ".temp", "eng-mgr")


@contextmanager
def transaction(d, shared, timeout):
    """One transaction that takes the write lock at its start: whoever comes second sees all that the first did.
    `machine_use` lies in the team's own database, or in machines_db, which several teams share."""
    db = sqlite3.connect(os.path.join(d, "eng.db"), timeout=timeout, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("ATTACH ? AS use", (os.path.join(d, os.path.expanduser(shared or "machines.db")),))
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")       # locks both files
        upgrade(db, d)
        assignment.ensure(db)
        tidy(db, d)
        yield db
        if db.in_transaction:
            db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    finally:
        db.close()


@contextmanager
def attempt(db):
    """Undo only this part of the open transaction if it fails. Fails itself if the part ended the transaction."""
    db.execute("SAVEPOINT attempt")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK TO attempt")
        raise
    finally:
        db.execute("RELEASE attempt")


def tidy(db, d):
    """This team's folder was moved: its machines come along."""
    before = state.read(db, "folder")
    if before != d:
        if before and not os.path.exists(before):
            for table in ("machine_use", "job_machine_use"):
                db.execute(f"UPDATE {table} SET team = ? WHERE team = ?", (d, before))
        state.value(db, "folder", d)


def col(db, sql, *a): return [r[0] for r in db.execute(sql, a)]


def note(db, who, task, act):
    db.execute("INSERT INTO log (at, who, task, act) VALUES (?,?,?,?)", (time.time(), who, task, act))


def get(db, no):
    t = db.execute("SELECT * FROM task WHERE id = ?", (no,)).fetchone()
    if not t:
        raise No(f"there is no task {no}")
    return reviews.with_verdict(db, t)


def put(db, no, **f):
    if f.get("state") == "NOGO":
        reviews.record(db, no)
        f["state"] = "RED"  # v7 representation. Readers use with_verdict.
    elif f.get("state") == "READY":
        reviews.reopen(db, no)  # Includes automatic sendbacks as well as lead edits.
    f["changed"] = time.time()
    db.execute(f"UPDATE task SET {', '.join(k + ' = ?' for k in f)} WHERE id = ?", (*f.values(), no))


def insert(db, **f):
    f = {"state": "READY", "changed": time.time(), **f}
    sql = f"INSERT INTO task ({', '.join(f)}) VALUES ({', '.join('?' * len(f))})"
    return db.execute(sql, tuple(f.values())).lastrowid


def read_server_pin(d, *, timeout):
    """Read the saved server identity without opening a team write transaction."""
    return read_state(d, state.SERVER_PIN, timeout=timeout)


def read_state(d, name, *, timeout):
    """Read one state entry without creating or upgrading a team."""
    uri = Path(d, "eng.db").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as db:
        return state.read(db, name)


read_tmux_pin = read_server_pin


@contextmanager
def snapshot_db(d, shared):
    """Only the private in-memory copy can be modified by a viewer."""
    def read(path):
        return closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=1))

    file = os.path.join(d, "eng.db")
    if not os.path.exists(file):
        raise No("no tasks yet: aem add")
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        with read(file) as real:
            real.backup(db)
        version = col(db, "PRAGMA user_version")[0]
        if version == 6:
            db.execute("BEGIN")
            migrate_state(db)
            db.commit()
        elif version != VERSION:
            raise No(f"eng.db has version {version}. AEM needs {VERSION}")
        assignment.ensure(db)
        with read(os.path.join(d, os.path.expanduser(shared or "machines.db"))) as real:
            real.execute("BEGIN")
            for table, schema in (("machine_use", MACHINE_USE), ("job_machine_use", JOB_USE)):
                db.execute(f"CREATE TABLE {table} " + schema)
                if table == "job_machine_use" and not col(real, "SELECT 1 FROM sqlite_master WHERE name=?", table):
                    continue
                db.executemany(f"INSERT INTO {table} VALUES (?,?,?,?,?)", real.execute(f"SELECT * FROM {table}"))
        yield db
