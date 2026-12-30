"""Both lease tables live in the shared file, or its read-only dashboard copy."""
import os

from domain.machine import Lease
from .db import col, folder


class MachineRepo:
    def __init__(self, db):
        self.db = db
        self.team = folder()

    def leases(self):
        rows = self.db.execute("""
            SELECT machine, team, project, 'task', task, until FROM machine_use
            UNION ALL SELECT machine, team, project, 'job', job, until FROM job_machine_use""")
        return {r[0]: Lease(*r, r[1] != self.team and not os.path.exists(r[1])) for r in rows}

    def mine(self):
        return [lease for lease in self.leases().values() if lease.team == self.team]

    def holders(self):
        return {m: lease.holder(self.team) for m, lease in self.leases().items()}

    def held(self, task):
        return col(self.db, "SELECT machine FROM machine_use WHERE task = ? AND team = ? ORDER BY machine",
                   task, self.team)

    def running(self, who):
        return bool(col(self.db, "SELECT 1 FROM machine_use JOIN task ON task.id = machine_use.task "
                        "WHERE machine_use.team = ? AND task.member = ? AND task.state = 'RUNNING' LIMIT 1",
                        self.team, who))

    def claim(self, machine, project, kind, number, until):
        lease = Lease(machine, self.team, project, kind, number, until)
        sql = ("INSERT INTO job_machine_use" if lease.kind == "job" else "INSERT OR REPLACE INTO machine_use")
        self.db.execute(sql + " VALUES (?,?,?,?,?)", (machine, self.team, project, number, until))

    def release(self, task):
        self.db.execute("DELETE FROM machine_use WHERE task = ? AND team = ?", (task, self.team))

    def release_job(self, job):
        self.db.execute("DELETE FROM job_machine_use WHERE team = ? AND job = ?", (self.team, job))

    def free(self, machine):
        self.db.execute("DELETE FROM machine_use WHERE machine = ?", (machine,))
