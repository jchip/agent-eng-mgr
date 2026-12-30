"""Persistence across separate, single-round loop processes on a private server."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from test_eng import Case, ROOT, eng
import loop
from store.timed import TimedRepo


class Restart(Case):
    def setUp(self):
        super().setUp()
        self.socket = os.path.join(self.dir, "server")
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "test", "cat")
        self.addCleanup(self.tmux, "kill-server")
        cfg = eng.team()
        cfg["meta"]["tmux"] = self.socket
        for member in cfg["members"].values():
            member.pop("pane", None)
        eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            loop.value(db, "mode", "live")

    def tmux(self, *args):
        return subprocess.run(["tmux", "-S", self.socket, *args], capture_output=True,
                              text=True, check=True, timeout=10).stdout

    def cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            eng.main([args[0], "--from", "ada", *args[1:]])

    def round(self):
        result = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"),
                                 "run", "--dir", self.team, "--rounds", "1"],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("the round failed:", result.stdout)

    def due(self, *ids):
        with eng.data() as db:
            db.executemany("UPDATE timed SET due=? WHERE id=?", [(time.time() - 300, i) for i in ids])

    def item(self, item):
        with eng.data() as db:
            return TimedRepo(db).get(item)

    def messages(self):
        with eng.data() as db:
            return [r[0] for r in db.execute("SELECT text FROM message ORDER BY id")]

    def test_schedules_persist_and_do_not_replay(self):
        self.cli("schedule", "add", "--in", "1m", "--name", "once")
        self.cli("schedule", "add", "--every", "2m", "--name", "repeat")
        self.cli("schedule", "add", "--in", "1m", "--name", "paused")
        self.cli("schedule", "add", "--in", "1m", "--name", "cancelled")
        self.cli("schedule", "pause", "3")
        self.cli("schedule", "cancel", "4")
        self.due(1, 2, 3)
        self.round()
        self.assertEqual([(self.item(i)["status"], self.item(i)["count"]) for i in range(1, 5)],
                         [("done", 1), ("active", 1), ("paused", 0), ("cancelled", 0)])
        self.assertGreater(self.item(2)["due"], time.time())
        messages = self.messages()
        self.assertEqual(len(messages), 2)
        self.assertTrue(any("once" in m for m in messages))
        self.assertTrue(any("repeat" in m for m in messages))
        self.round()
        self.assertEqual(self.messages(), messages)
        self.assertEqual(self.item(2)["count"], 1)
        self.cli("schedule", "resume", "3")
        self.round()
        self.assertEqual(self.item(3)["count"], 1)
        self.assertEqual(self.item(4)["count"], 0)

    def test_log_monitor_restores_offset(self):
        path = Path(self.dir, "watch.log")
        path.write_text("ready old\n")
        self.cli("monitor", "add", "--every", "10s", "--log", str(path), "--match", "ready", "--max-runs", "2")
        self.due(1)
        self.round()
        self.assertEqual(self.item(1)["count"], 0)
        with path.open("a") as out:
            out.write("ready first\n")
        self.due(1)
        self.round()
        first = self.item(1)
        self.assertEqual((first["count"], first["spec"]["pos"]), (1, path.stat().st_size))
        messages = self.messages()
        self.round()
        self.assertEqual(self.messages(), messages)
        self.due(1)
        self.round()
        self.assertEqual(self.item(1)["count"], 1)
        with path.open("a") as out:
            out.write("ready second\n")
        self.due(1)
        self.round()
        self.assertEqual((self.item(1)["count"], self.item(1)["status"]), (2, "done"))
        self.assertEqual(len(self.messages()), 2)

    def test_until_wait_recovers_across_processes(self):
        path = Path(self.dir, "wait.log")
        path.write_text("ready old\n")
        task = self.add("wait for log")
        self.gets("ada", task)
        by = time.strftime("%H:%M", time.localtime(time.time() + 3600))
        eng.until("ada", task, str(path), ["ready"], by)
        self.round()
        with eng.data() as db:
            self.assertIsNone(loop.value(db, "untils")[str(task)]["ended"])
        with path.open("a") as out:
            out.write("ready new\n")
        self.round()
        with eng.data() as db:
            saved = loop.value(db, "untils")[str(task)]
        self.assertEqual((saved["ended"], saved["line"], saved["pos"]), ("matched", "ready new", path.stat().st_size))
        self.round()
        with eng.data() as db:
            self.assertEqual(loop.value(db, "untils")[str(task)], saved)
