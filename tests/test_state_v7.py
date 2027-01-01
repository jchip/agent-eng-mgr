"""Offline rehearsal on a copy of a populated team and its shared leases."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_eng import ROOT, eng
import loop
from store import assignment, migrations, state, timed_watch
from store.db import snapshot_db, transaction
from store.timed import TimedRepo

ADDED_KEYS = {"hold_stops", "timed_wakes", "machine_plugins", "clear_contexts", "claude_models", "claude_model_epochs",
              "answer_receipts", "ready_assignments", "task_activity"}
ASSIGNMENTS = [(1, "senior", None), (2, "staff", "m"), (4, None, "other")]


def inventory(folder):
    wait = dict(id=4321, member="m", task=1, at=4.5, file="events", matches=["done"], pos=13,
                anchor={"dev": 1, "ino": 2, "hash": "sample"}, by=25, ended=None, ended_at=None)
    return dict(
        folder=folder, mode="live", beat=2.5, awake=1, shuffled=2, tmux=["12", "34"],
        lead_woke=2.5, waiter="request", waiter_live=dict(id="request", pid=12, at=7, every=3),
        lead_wake=dict(tries=2, last_at=2, gone=False, pane="%2", blocked_since=3, blocked_why="draft"),
        lead_context=dict(server=["12", "34"], panes={"lead": dict(pane="%2", context_left=0)}),
        warned_free_ok=[], states={"m": dict(state="busy", session="s", since=1, used=321, quota=0,
            timer_end=80, timer_session="s", timer_duration=25, last_timer_end=60, model="Example",
            context_left=9, context_unknown=False, all_short=False, future={"tag": [None, True]}),
            "old": {"since": None, "context_unknown": True}, "retired": {"context_unknown": None}},
        busy_after_idle={"m": 2}, end_wait_busy={"m": 3}, had_env=["m"], pins={"m": [42, None]},
        heard={"m": ["member", "lead"]}, rest_from={"m": 3}, out_clear={"m": dict(at=4, done=False)},
        out_keep=["old"], wait_hist={"m": [1, 0]}, wait_sample_at=6, free_told={"m": 9},
        idle_ok={"m": dict(since=2, until=8, why="rest")}, idle_ok_expired=["missing"],
        saved={"m": dict(at=5, file="handoff", session="s", deferred_task=2)},
        deferred={"2": dict(file="handoff", prefer="m", at=1)}, task_quiet={"2": "12:00-13:00"},
        escalate_tasks=[1, 2], escalated_reports=[1],
        reservations={"2": dict(member="m", not_before=30, at=3, warned_late=False)},
        machine_holds={"free": dict(by="lead", why="service", since=1, until=33)},
        machine_holds_expired={"gone": dict(until=3)}, p1_busy_since={"2:node": 2}, bottle={"2": 4},
        batch=[dict(key=k, mark="LATER", text="pending", member=None, task=2, at=2, helper="lead")
               for k in ("second", "first")], seen=["legacy", "earlier"], checkin_seq=8, checkin_skip="quiet",
        checkin_last=dict(at=1, free={"m": 42}, ready=[2], done=[]), checkin_waited={"old": 3},
        jam_log_queue={"q": "entry"}, jam_log_waits={"m": "other"},
        checks={"sample": dict(seq=1, last_run=6, ok_at=5, err_seq=1, busy={"node": "maintenance"},
                 busy_seen={"node": dict(told_at=5, free_since=None)}, tell_lines={"warning": 2},
                 tell_active={}, history=[dict(at=6, ok=False, summary="timeout")], extra=42)},
        untils={"1": wait, "3": dict(wait, id=71, task=3, ended="matched", ended_at=7,
                                      matched="done", line="done now")},
        hold_stops={"3": {"member": "other", "key": "hold-stop 3 8"}},
        timed_wakes={"m": "timed wake sample", "sent": None},
        answer_receipts={"m": dict(task=1, start=40, report=12, read=False)},
        machine_plugins={"sample": dict(last_run=7, ok=True, ok_at=7, err_seq=None, observed_at=6,
                                        history=[{"at": 7, "ok": True, "summary": "1 machine"}],
                                        machines=[{"name": "node", "reachability": "reachable", "in_use": False}],
                                        config={"name": "sample", "enabled": True})},
        clear_contexts={"m": {"typed": 7, "used": 300, "confirmed": 6}},
        claude_models={"m": {"config": [["sample"], "%2"], "identity": ["session", 12], "model": "Example"}},
        claude_model_epochs={"m": 0, "other": 3},
        task_activity={"4": dict(member="other", start=3, focus=True, since=8.5, warned=True)},
        ready_assignments={"other": dict(task=4, at=8)},
        unknown={"odd": [True, 0, "λ"]})


def tables(db):
    return {name: [tuple(row) for row in db.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
            for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name!='loop'")}


class Migration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "copy"
        source = self.root / "source"
        source.mkdir()
        self.raw = {k: json.dumps(v) for k, v in inventory(str(self.work)).items()}
        self.raw["legacy"] = "{invalid"
        with closing(sqlite3.connect(source / "eng.db")) as db:
            db.executescript(migrations.SCHEMA)
            db.execute("PRAGMA user_version=6")
            db.executemany("INSERT INTO loop VALUES (?,?)", self.raw.items())
            db.executemany("""INSERT INTO task(id,title,kind,priority,level,state,member,changed)
                              VALUES (?, 'work','read',1,'low',?,?,1)""",
                           [(1, "RUNNING", "m"), (2, "READY", "m"), (3, "WAITS", "other"), (4, "READY", "other")])
            assignment.ensure(db)
            db.executemany("INSERT INTO task_assignment VALUES (?, ?, ?)", ASSIGNMENTS)
            db.executescript("""
                INSERT INTO worked_on VALUES(1,'m');
                INSERT INTO task_after VALUES(2,1);
                INSERT INTO task_looks_at VALUES(3,1);
                INSERT INTO task_who VALUES(2,'m','only');
                INSERT INTO task_machine VALUES(1,'node');
                INSERT INTO notice VALUES(1,'pending',4,'ACT','m',1,'notice','lead',NULL,'next',NULL);
                INSERT INTO message VALUES(1,'m','message');
                INSERT INTO report VALUES(1,1,3,'m','GREEN','progress','file');
                INSERT INTO old_name VALUES('previous','m');
                INSERT INTO log VALUES(1,1,'m',1,'started');
            """)
            db.execute("ATTACH ? AS use", (str(source / "machines.db"),))
            migrations.shared_schema(db)
            db.execute("INSERT INTO use.machine_use VALUES('node',?,'sample',1,99)", (str(self.work),))
            db.execute("INSERT INTO use.job_machine_use VALUES('worker',?,'sample',1,99)", (str(self.work),))
            repo = TimedRepo(db)
            repo.add("job", "job", "lead", 7, {"argv": ["sample"]})
            repo.add("monitor", "monitor", "m", 9, {"matches": ["finished"]})
            db.execute("UPDATE timed SET status='running' WHERE id=1")
            db.execute("INSERT INTO job_run VALUES(1,1,7,NULL,NULL,'log','running',0,0,'token')")
            db.commit()
            self.before = tables(db)
        shutil.copytree(source, self.work)
        self.path = self.work / "eng.db"

    def rollback(self, target):
        return subprocess.run([sys.executable, "-B", "-m", "store.rollback", str(self.path), str(target)],
                              cwd=Path(ROOT, "eng"), capture_output=True, timeout=10)

    def assert_restored(self, db, expected_tables):
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(tables(db), expected_tables)
        restored = dict(db.execute("SELECT * FROM loop"))
        self.assertEqual(restored.keys(), self.raw.keys())
        for key, raw in self.raw.items():
            if key == "legacy":
                self.assertEqual(restored[key], raw)
            else:
                self.assertEqual(json.loads(restored[key]), json.loads(raw), key)

    def test_full_roundtrip(self):
        self.assertEqual(self.raw.keys() - {"unknown", "legacy"}, state.SCALARS.keys() | state.RECORDS.keys())
        with transaction(str(self.work), None, 2) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='loop'").fetchone())
            self.assertEqual(db.execute("SELECT used FROM member_runtime WHERE member='m'").fetchone()[0], 321)
            self.assertEqual(db.execute("SELECT context_unknown FROM member_runtime WHERE member='m'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT key FROM task_hold_stop WHERE task_id='3'").fetchone()[0], "hold-stop 3 8")
            self.assertEqual(dict(db.execute("SELECT member, wake FROM member_timed_wake")),
                             {"m": "timed wake sample", "sent": None})
            self.assertEqual(db.execute("SELECT observed_at FROM machine_plugin_runtime WHERE name='sample'").fetchone()[0], 6)
            self.assertEqual(db.execute("SELECT confirmed FROM member_clear_context WHERE member='m'").fetchone()[0], 6)
            config, identity, model = db.execute("SELECT config, identity, model FROM member_claude_model WHERE member='m'").fetchone()
            self.assertEqual((json.loads(config), json.loads(identity), model), ([["sample"], "%2"], ["session", 12], "Example"))
            self.assertEqual(dict(db.execute("SELECT member, generation FROM member_claude_model_epoch")), {"m": 0, "other": 3})
            self.assertEqual(db.execute("SELECT id FROM log_wait WHERE task=1").fetchone()[0], 4321)
            self.assertEqual(db.execute("SELECT count(*) FROM checkin_batch").fetchone()[0], 2)
            self.assertEqual(set(dict(db.execute("SELECT name,raw FROM state_extension"))), {"unknown", "legacy"})
            for key, raw in self.raw.items():
                if key != "legacy":
                    self.assertEqual(loop.value(db, key), json.loads(raw), key)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT OR REPLACE INTO use.machine_use VALUES ('worker','other','sample',1,8)")
        self.assertEqual(len(TimedRepo.pending(str(self.work), 10)), 2)
        with transaction(str(self.work), None, 2) as restarted:
            actual = tables(restarted)
            self.assertEqual({name: actual[name] for name in self.before}, self.before)
            self.assertEqual(actual["task_assignment"], ASSIGNMENTS)
            for task, owner in ((2, "m"), (4, "other")):
                self.assertIsNotNone(assignment.returning(restarted, task, owner))
            for key in ADDED_KEYS:
                self.assertEqual(state.read(restarted, key), json.loads(self.raw[key]))
        with snapshot_db(str(self.work), None) as snap:
            self.assertEqual(loop.value(snap, "states")["m"]["used"], 321)
        target = self.root / "restored.db"
        result = self.rollback(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        with closing(sqlite3.connect(target)) as db:
            self.assert_restored(db, self.before)
        with closing(sqlite3.connect(self.work / "machines.db")) as shared, \
             closing(sqlite3.connect(self.root / "source" / "machines.db")) as original:
            self.assertEqual(tables(shared), tables(original))

    def test_pre_seniority_v6_gets_an_empty_assignment_table(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TABLE task_assignment")
            db.commit()
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)
            original = tables(db)
        before = self.path.read_bytes()
        with snapshot_db(str(self.work), None) as snap:
            self.assertEqual(snap.execute("SELECT * FROM task_assignment").fetchall(), [])
        self.assertEqual(self.path.read_bytes(), before)
        expected = {**original, "task_assignment": []}
        with transaction(str(self.work), None, 2) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)
            actual = tables(db)
            self.assertEqual({name: actual[name] for name in expected}, expected)
        target = self.root / "pre-seniority-restored.db"
        result = self.rollback(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        with closing(sqlite3.connect(target)) as db:
            self.assert_restored(db, expected)

    def test_upgrade_failure_rolls_back_all_ddl_and_data(self):
        export = state.export
        def corrupt(db):
            return dict(export(db), mode='"wrong"')
        with patch.object(state, "export", corrupt), self.assertRaisesRegex(eng.No, "round-trip"):
            with transaction(str(self.work), None, 2):
                self.fail("entered a transaction with changed data")
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with transaction(str(self.work), None, 2) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)
                raise RuntimeError("abort")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertEqual(dict(db.execute("SELECT * FROM loop")), self.raw)
            self.assertEqual(tables(db), self.before)

    def test_rollback_refuses_wrong_version_and_overwrite(self):
        target = self.root / "output"
        self.assertNotEqual(self.rollback(target).returncode, 0)
        self.assertFalse(target.exists())
        with transaction(str(self.work), None, 2):
            pass
        original = self.path.read_bytes()
        target.write_bytes(b"existing")
        for path in (self.path, target):
            self.assertNotEqual(self.rollback(path).returncode, 0)
        self.assertEqual(target.read_bytes(), b"existing")
        self.assertEqual(self.path.read_bytes(), original)

    def test_duplicate_unnamed_legacy_rows_cannot_be_silently_combined(self):
        # SQLite permits multiple NULLs in a non-integer primary key.
        with closing(sqlite3.connect(self.path)) as db:
            db.executemany("INSERT INTO loop VALUES(NULL,?)", [("1",), ("2",)])
            db.commit()
        with self.assertRaisesRegex(eng.No, "duplicate"):
            with transaction(str(self.work), None, 2):
                pass
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT value FROM loop WHERE name IS NULL ORDER BY rowid").fetchall(),
                             [("1",), ("2",)])

    def test_broken_copy_cannot_publish_a_partial_rollback(self):
        with transaction(str(self.work), None, 2) as db:
            db.execute("UPDATE engine_state SET has_untils=0")
        target = self.root / "lost-waits.db"
        self.assertNotEqual(self.rollback(target).returncode, 0)
        self.assertFalse(target.exists())

    def test_snapshot_before_upgrade_and_native_writes_after(self):
        before = self.path.read_bytes()
        self.assertEqual(len(TimedRepo.pending(str(self.work), 10)), 2)
        with snapshot_db(str(self.work), None) as snap:
            self.assertEqual(loop.value(snap, "mode"), "live")
            loop.value(snap, "mode", "off")
        self.assertEqual(self.path.read_bytes(), before)
        with transaction(str(self.work), None, 2) as db:
            db.execute("UPDATE member_runtime SET used=500 WHERE member='m'")
            members = loop.value(db, "states")
            self.assertEqual(members["m"]["used"], 500)
            members["m"]["state"] = "idle"
            loop.value(db, "states", members)
            loop.value(db, "batch", [])
            loop.value(db, "checks", {})
            loop.value(db, "mode", "off")
            state.discard(db, "beat")
            loop.value(db, "future", [False, None])
        self.assertEqual(len(TimedRepo.pending(str(self.work), 10)), 1)
        output = self.root / "offline.db"
        result = self.rollback(output)
        self.assertEqual(result.returncode, 0, result.stderr)
        with closing(sqlite3.connect(output)) as db:
            raw = dict(db.execute("SELECT * FROM loop"))
        self.assertEqual(json.loads(raw["states"]), members)
        self.assertEqual(json.loads(raw["batch"]), [])
        self.assertEqual(json.loads(raw["checks"]), {})
        self.assertEqual(json.loads(raw["future"]), [False, None])
        self.assertNotIn("beat", raw)

    def test_previous_v7_layout_can_be_read_updated_and_rolled_back(self):
        original = {key: spec for key, spec in state.RECORDS.items() if key not in ADDED_KEYS}
        runtime = original["states"]
        original["states"] = replace(runtime, fields={k: v for k, v in runtime.fields.items() if k != "context_unknown"})
        with patch.object(state, "RECORDS", original), patch.object(state, "ADDED_RECORDS", {}):
            with transaction(str(self.work), None, 2) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)
                self.assertIsNotNone(db.execute("SELECT raw FROM state_extension WHERE name='timed_wakes'").fetchone())

        before = self.path.read_bytes()
        with snapshot_db(str(self.work), None) as db:
            self.assertIs(state.read(db, "states")["old"]["context_unknown"], True)
            self.assertIsNone(state.read(db, "timed_wakes")["sent"])
            self.assertIs(state.read(db, "answer_receipts")["m"]["read"], False)
        target = self.root / "earlier-v7-restored.db"
        result = self.rollback(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.path.read_bytes(), before)
        with closing(sqlite3.connect(target)) as db:
            self.assertEqual(tables(db), self.before)
            self.assertEqual(json.loads(db.execute("SELECT value FROM loop WHERE name='claude_models'").fetchone()[0]),
                             json.loads(self.raw["claude_models"]))

        with self.assertRaisesRegex(RuntimeError, "abort additive write"):
            with transaction(str(self.work), None, 2) as db:
                state.value(db, "timed_wakes", {})
                raise RuntimeError("abort additive write")
        with snapshot_db(str(self.work), None) as db:
            self.assertEqual(state.read(db, "timed_wakes"), json.loads(self.raw["timed_wakes"]))
            self.assertFalse(state.has_column(db, "engine_state", "has_timed_wakes"))
        with transaction(str(self.work), None, 2) as db:
            state.value(db, "timed_wakes", {"m": None})
            members = state.read(db, "states")
            state.value(db, "states", members)
        with transaction(str(self.work), None, 2) as db:
            self.assertEqual(state.read(db, "timed_wakes"), {"m": None})
            self.assertEqual(state.read(db, "states"), members)
            self.assertEqual(db.execute("SELECT context_unknown FROM member_runtime WHERE member='old'").fetchone()[0], 1)
            self.assertIsNone(db.execute("SELECT raw FROM state_extension WHERE name='timed_wakes'").fetchone())

    def test_read_only_event_plan_survives_the_first_v7_upgrade(self):
        with closing(sqlite3.connect(self.path)) as db:
            repo = TimedRepo(db)
            waiting = repo.add("job", "waiting", "m", 11, {})
            repo.change(waiting, "waiting")
            db.commit()
        before = self.path.read_bytes()
        watch = timed_watch.TimedWatch(str(self.work), 30)
        self.addCleanup(watch.close)
        expected = timed_watch.Plan((9,), (11,), (("running", "log"),), (33, 35.001), keep_awake=True)
        self.assertTrue(watch.refresh())
        self.assertEqual(watch.plan, expected)
        self.assertEqual(self.path.read_bytes(), before)
        with transaction(str(self.work), None, 2):
            pass
        self.assertTrue(watch.refresh())
        self.assertEqual(watch.plan, expected)
        with transaction(str(self.work), None, 2) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)
            state.value(db, "mode", "dry")
        watch.close()
        self.assertTrue(watch.refresh())
        self.assertEqual(watch.plan, timed_watch.Plan(jobs=(("running", "log"),)))

    def test_legacy_shapes_and_unknown_fields(self):
        odd = dict(states={"m": dict(state="idle", quota="unknown", used=2**80, future=[None])},
                   lead_woke={"last": 1}, jam_log_waits="old entry", waiter_live={},
                   pins={"m": [1]}, idle_ok_expired=["old", "old"], had_env=None)
        with closing(sqlite3.connect(self.path)) as db:
            db.executemany("INSERT OR REPLACE INTO loop VALUES (?,?)", [(k, json.dumps(v)) for k, v in odd.items()])
            db.commit()
        with transaction(str(self.work), None, 2) as db:
            for key, value in odd.items():
                self.assertEqual(loop.value(db, key), value)
            self.assertEqual(loop.value(db, "pins", {"m": [2, "start"]}), {"m": [2, "start"]})
            self.assertIsNone(db.execute("SELECT 1 FROM state_extension WHERE name='pins'").fetchone())
