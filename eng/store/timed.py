"""One persistent row per request and one per attempt. Caller owns the transaction."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from domain.errors import No


class TimedRepo:
    def __init__(self, db):
        self.db = db

    def exists(self):
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE name='timed'").fetchone() is not None

    @classmethod
    def pending(cls, folder, now):
        """Avoid taking a writer lock on both databases when there is no work."""
        path = Path(folder, "eng.db")
        if not path.exists():
            return []
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("BEGIN")
            if not cls(db).exists():
                return []
            # The read-only scheduler probe can precede the first writer.
            if db.execute("PRAGMA user_version").fetchone()[0] == 6:
                live = db.execute("SELECT 1 FROM loop WHERE name='mode' AND value=?", (json.dumps("live"),)).fetchone()
            else:
                live = db.execute("SELECT 1 FROM engine_state WHERE mode='live'").fetchone()
            return db.execute("""
                SELECT id, due, spec FROM timed WHERE status IN ('running','cancelling')
                OR (status IN ('active','waiting') AND due <= ? AND ?) ORDER BY due, id""",
                (now, bool(live))).fetchall()

    def add(self, kind, name, owner, due, spec):
        self.db.execute("""CREATE TABLE IF NOT EXISTS timed (
            id INTEGER PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, owner TEXT NOT NULL,
            due REAL, status TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0, spec TEXT NOT NULL)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS job_run (
            id INTEGER PRIMARY KEY, item INTEGER NOT NULL REFERENCES timed, started REAL NOT NULL,
            ended REAL, rc INTEGER, log TEXT, result TEXT NOT NULL, late INTEGER, changed INTEGER,
            token TEXT UNIQUE)""")
        self.db.execute("CREATE INDEX IF NOT EXISTS run_item ON job_run(item, id)")
        return self.db.execute("""INSERT INTO timed (kind,name,owner,due,status,spec)
            VALUES (?,?,?,?,'active',?)""", (kind, name, owner, due, json.dumps(spec))).lastrowid

    def record(self, row):
        last = self.db.execute("SELECT * FROM job_run WHERE item=? ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
        return dict(row, spec=json.loads(row["spec"]), last=dict(last) if last else {})

    def get(self, item, kind=None):
        row = self.exists() and self.db.execute("SELECT * FROM timed WHERE id=?", (item,)).fetchone()
        if not row or (kind and row["kind"] != kind):
            raise No(f"no such {kind or 'request'} {item}")
        return self.record(row)

    def items(self, kind=None, active=False):
        if not self.exists():
            return []
        query = "SELECT * FROM timed WHERE (? IS NULL OR kind=?)"
        if active:
            query += " AND status NOT IN ('cancelled','done')"
        return [self.record(r) for r in self.db.execute(query + " ORDER BY due, id", (kind, kind))]

    def jobs(self, watch_tokens=(), limit=20):
        rows = self.items("job")
        active = [r for r in rows if r["status"] not in ("cancelled", "done")]
        ended = [r for r in reversed(rows) if r["status"] in ("cancelled", "done")]
        kept = [r for r in ended if r["last"].get("token") in watch_tokens]
        extra = [r for r in ended if r["last"].get("token") not in watch_tokens][:limit]
        return active + kept + extra

    def archive_candidates(self, cutoff, item):
        if not self.exists():
            return []
        return self.db.execute("""
            SELECT job_run.id AS run, item, kind, ended, log, token FROM job_run JOIN timed ON timed.id = item
            WHERE ended <= ? AND log IS NOT NULL AND result <> 'wrapper lost' AND (? IS NULL OR item = ?)
              AND (timed.status IN ('cancelled', 'done') OR job_run.id <
                   (SELECT max(newer.id) FROM job_run AS newer WHERE newer.item = timed.id))
            ORDER BY ended, job_run.id""", (cutoff, item, item)).fetchall()

    def advance(self, item, due):
        self.db.execute("UPDATE timed SET spec=?,due=?,status=? WHERE id=?",
                        (json.dumps(item["spec"]), due, "active" if due else "done", item["id"]))

    def change(self, item, status):
        if status in ("done", "cancelled"):
            self.db.execute("UPDATE timed SET due=NULL,status=? WHERE id=?", (status, item))
        else:
            self.db.execute("UPDATE timed SET status=? WHERE id=?", (status, item))

    def start(self, item, at, token, path):
        self.db.execute("""INSERT INTO job_run(item,started,log,result,late,changed,token)
            VALUES (?,?,?,'running',?,?,?)""", (item["id"], at, path, at - item["due"] > 2, False, token))
        self.db.execute("UPDATE timed SET count=count+1,status='running',spec=? WHERE id=?",
                        (json.dumps(item["spec"]), item["id"]))

    def finish(self, item, at, rc, result, due, changed):
        self.db.execute("UPDATE job_run SET ended=?,rc=?,result=?,changed=? WHERE id=?",
                        (at, rc, result, changed, item["last"]["id"]))
        state = "cancelled" if item["status"] == "cancelling" else "done" if due is None else "active"
        self.db.execute("UPDATE timed SET due=?,status=? WHERE id=?", (due, state, item["id"]))
