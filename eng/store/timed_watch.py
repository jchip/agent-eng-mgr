"""Read a new deadline plan only when the team's SQLite data version changes."""
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from .loop_notices import failed_wake
from .state import read


@dataclass(frozen=True)
class Plan:
    active: tuple = ()
    waiting: tuple = ()
    jobs: tuple = ()
    expiry: tuple = ()
    keep_awake: bool = False
    monitors: tuple = ()                                   # active log monitors: (due, item, log)
    watched: tuple = field(default=(), compare=False)      # running jobs, with all that their check-ins depend on


def read_plan(db, check_ttl):
    with db:
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE name IN ('task', 'timed')")}
        if "task" not in tables:
            return Plan()
        legacy = db.execute("PRAGMA main.user_version").fetchone()[0] == 6
        live = setting(db, "mode", legacy) == "live"
        needed = live and work_pending(db, legacy)
        if "timed" not in tables:
            return Plan(keep_awake=needed)
        due = {status: [] for status in ("active", "waiting")}
        jobs, monitors, hosted = [], [], False
        for kind, status, at, no, watched_log, log in db.execute("""
            SELECT kind, status, due, id, json_extract(spec, '$.log'), (SELECT log FROM job_run WHERE item = timed.id ORDER BY id DESC LIMIT 1)
            FROM timed WHERE status IN ('active','waiting','running','cancelling') ORDER BY due, id
        """):
            # A monitor recurs without end. It polls while the host is up, but never keeps it up.
            hosted |= kind != "monitor" and (status not in due or at is not None)
            if status in due:
                if live and at is not None:
                    due[status].append(at)
                    if status == "active" and watched_log is not None:
                        monitors.append((at, no, watched_log))
            else:
                jobs.append((status, log))
        expiry = []
        if due["waiting"]:
            if legacy:
                settings = {name: json.loads(raw) for name, raw in db.execute(
                    "SELECT name, value FROM loop WHERE name IN ('machine_holds', 'checks')")}
            else:
                settings = {name: read(db, name) for name in ("machine_holds", "checks")}
            expiry.extend(h["until"] for h in (settings.get("machine_holds") or {}).values() if h.get("until"))
            expiry.extend(c["ok_at"] + check_ttl + .001 for c in (settings.get("checks") or {}).values()
                          if c.get("ok_at") is not None and c.get("busy"))
        return Plan(tuple(due["active"]), tuple(due["waiting"]), tuple(jobs), tuple(expiry), needed or (live and hosted),
                    monitors=tuple(monitors), watched=watched(db, legacy))


def watched(db, legacy):
    """(item, saved watch, answer, state of the owner, its failed wake) of each running job."""
    rows = db.execute("""SELECT t.id, t.kind, t.name, t.owner, t.status, t.spec, r.started, r.log, r.token
                         FROM timed t JOIN job_run r ON r.id = (SELECT max(id) FROM job_run WHERE item = t.id)
                         WHERE t.kind = 'job' AND t.status = 'running' AND r.log IS NOT NULL""").fetchall()
    if not rows:
        return ()
    saved = [setting(db, name, legacy) or {} for name in ("job_watch", "job_answers", "states", "timed_wakes")]
    return tuple((dict(id=no, kind=kind, name=name, owner=owner, status=status, spec=json.loads(spec),
                       last=dict(started=started, log=log, token=token)),
                  saved[0].get(token), saved[1].get(token), saved[2].get(owner) or {}, failed_wake(db, owner, saved[3]))
                 for no, kind, name, owner, status, spec, started, log, token in rows)


def setting(db, name, legacy):
    if legacy:
        row = db.execute("SELECT value FROM loop WHERE name = ?", (name,)).fetchone()
        return json.loads(row[0]) if row else None
    return read(db, name)


def work_pending(db, legacy):
    tasks = db.execute("""SELECT 1 FROM task WHERE state = 'RUNNING'
                          OR (state = 'READY' AND not_before IS NOT NULL AND hold = '') LIMIT 1""").fetchone()
    return bool(tasks or any((setting(db, "timed_wakes", legacy) or {}).values())
                or any(not w.get("ended") for w in (setting(db, "untils", legacy) or {}).values()))


class TimedWatch:
    def __init__(self, folder, check_ttl):
        self.path, self.check_ttl = Path(folder, "eng.db"), check_ttl
        self.db, self.identity, self.version = None, None, None
        self.plan = Plan()

    def close(self):
        if self.db is not None:
            self.db.close()
        self.db, self.identity, self.version = None, None, None
        self.plan = Plan()

    def refresh(self):
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            changed = self.db is not None
            self.close()
            return changed
        identity = stat.st_dev, stat.st_ino
        if identity != self.identity:
            self.close()
            self.db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1)
            self.identity = identity
        version = self.db.execute("PRAGMA data_version").fetchone()[0]
        if version == self.version:
            return False
        self.plan = read_plan(self.db, self.check_ttl)
        self.version = version
        return True
