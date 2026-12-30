"""Read a new deadline plan only when the team's SQLite data version changes."""
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .state import read


@dataclass(frozen=True)
class Plan:
    active: tuple = ()
    waiting: tuple = ()
    jobs: tuple = ()
    expiry: tuple = ()


def read_plan(db, check_ttl):
    with db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'timed'").fetchone():
            return Plan()
        legacy = db.execute("PRAGMA main.user_version").fetchone()[0] == 6
        if legacy:
            live = db.execute("SELECT value FROM loop WHERE name = 'mode'").fetchone() == (json.dumps("live"),)
        else:
            live = read(db, "mode") == "live"
        due = {status: [] for status in ("active", "waiting")}
        jobs = []
        for status, at, log in db.execute("""
            SELECT status, due, (SELECT log FROM job_run WHERE item = timed.id ORDER BY id DESC LIMIT 1)
            FROM timed WHERE status IN ('active','waiting','running','cancelling') ORDER BY due, id
        """):
            if status in due:
                if live and at is not None:
                    due[status].append(at)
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
        return Plan(tuple(due["active"]), tuple(due["waiting"]), tuple(jobs), tuple(expiry))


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
