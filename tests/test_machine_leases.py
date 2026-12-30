"""A writer that knows only the five original columns must still respect jobs."""
import sqlite3
from test_eng import Case, eng
import dash


class SharedLeases(Case):
    def test_job_blocks_old_and_new_task_writers(self):
        with eng.data() as db:
            db.execute("INSERT INTO use.job_machine_use VALUES ('bench', 'other', 'other', 5, NULL)")
            self.assertEqual(len(list(db.execute("PRAGMA use.table_info(machine_use)"))), 5)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT OR REPLACE INTO machine_use VALUES ('bench', 'old', 'old', 1, NULL)")
        self.refused("ada", self.add(machines=["bench"]), "job 5")
        self.assertIn("job 5", eng.screen(eng.status()))
        self.assertIn("job 5", eng.screen(eng.status(dash.copied)))
        self.no("job 5", eng.free, "lead", "bench", True)

    def test_task_blocks_job_and_failed_claim_leaves_original_lease(self):
        task = self.add(machines=["bench"])
        self.gets("ada", task)
        with eng.data() as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO use.job_machine_use VALUES ('bench', 'other', 'other', 5, NULL)")
            db.execute("INSERT INTO use.job_machine_use VALUES ('vm-1', 'other', 'other', 5, NULL)")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE use.job_machine_use SET machine = 'bench'")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE use.machine_use SET machine = 'vm-1'")
        self.assertEqual(self.used(), {"bench": task})

    def test_config_cannot_orphan_held_job(self):
        import json
        with eng.data() as db:
            db.execute("INSERT INTO use.job_machine_use VALUES ('bench', ?, 'one', 5, NULL)", (eng.folder(),))
        cfg = eng.team()
        cfg["machines_db"] = "new.db"
        self.no("machines_db", eng.config, "lead", json.dumps(cfg))
        cfg = eng.team()
        cfg["machines"].pop("bench")
        self.no("in use", eng.config, "lead", json.dumps(cfg))
