"""Log watches survive replacement and regrowth across fresh loop processes."""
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


class LogRecovery(Case):
    def setUp(self):
        super().setUp()
        self.socket = os.path.join(self.dir, "tmux")
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "test", "cat")
        self.addCleanup(self.tmux, "kill-server")

    def tmux(self, *args):
        subprocess.run(["tmux", "-S", self.socket, *args], check=True, capture_output=True, timeout=10)

    def setup_watches(self, name):
        self.team = self.new_team(name)
        cfg = eng.team()
        cfg["meta"]["tmux"] = self.socket
        for member in cfg["members"].values():
            member.pop("pane", None)
        eng.config("lead", json.dumps(cfg))
        self.path = Path(self.dir, name + ".log")
        self.path.write_bytes(b"marker old\n" + b"history\n" * 6 + b"fill\n")
        self.task = self.add("watch")
        self.gets("ada", self.task)
        by = time.strftime("%H:%M", time.localtime(time.time() + 3600))
        eng.until("ada", self.task, str(self.path), ["marker"], by)
        with contextlib.redirect_stdout(io.StringIO()):
            eng.main(["monitor", "--from", "ada", "add", "--every", "10s", "--log", str(self.path), "--match", "marker"])
        with eng.data() as db:
            loop.value(db, "mode", "live")

    def round(self):
        with eng.data() as db:
            db.execute("UPDATE timed SET due=? WHERE id=1", (time.time() - 1,))
        p = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), "run", "--dir", self.team,
                            "--rounds", "1"], capture_output=True, text=True, timeout=15)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("the round failed:", p.stdout)

    def states(self):
        with eng.data() as db:
            return loop.value(db, "untils")[str(self.task)], TimedRepo(db).get(1)

    def test_replacement_and_regrowth_are_read_from_start(self):
        for variant in ("equal", "larger", "regrown", "missing"):
            with self.subTest(variant=variant):
                self.setup_watches(variant)
                if variant == "regrown":
                    self.path.write_bytes(b"marker found\n" + b"x" * 100 + b"\n")
                else:
                    self.path.rename(self.path.with_suffix(".old"))
                    if variant == "missing":
                        self.round()
                        u, monitor = self.states()
                        self.assertEqual((u["pos"], monitor["spec"]["pos"]), (64, 64))
                    size = 64 if variant == "equal" else 128
                    self.path.write_bytes(b"marker found\n" + b"x" * (size - 14) + b"\n")
                self.round()
                u, monitor = self.states()
                self.assertEqual(u["ended"], "matched")
                self.assertEqual(monitor["count"], 1)
                self.assertIn("marker found", monitor["last"]["result"])

    def test_existing_history_and_ordinary_append_do_not_replay(self):
        self.setup_watches("append")
        self.round()
        self.round()
        u, monitor = self.states()
        self.assertIsNone(u["ended"])
        self.assertEqual(monitor["count"], 0)
        with self.path.open("ab") as out:
            out.write(b"marker new\n")
        self.round()
        u, monitor = self.states()
        self.assertEqual((u["ended"], monitor["count"]), ("matched", 1))
        self.round()
        self.assertEqual(self.states()[1]["count"], 1)

    def test_legacy_offsets_are_adopted_without_replay(self):
        self.setup_watches("legacy")
        with eng.data() as db:
            waits = loop.value(db, "untils")
            waits[str(self.task)].pop("anchor")
            loop.value(db, "untils", waits)
            monitor = TimedRepo(db).get(1)
            monitor["spec"].pop("anchor")
            db.execute("UPDATE timed SET spec=? WHERE id=1", (json.dumps(monitor["spec"]),))
        self.round()
        u, monitor = self.states()
        self.assertIsNone(u["ended"])
        self.assertEqual(monitor["count"], 0)
        self.assertEqual(set(u["anchor"]), {"dev", "ino", "hash"})
        self.assertEqual(set(monitor["spec"]["anchor"]), {"dev", "ino", "hash"})
        with self.path.open("ab") as out:
            out.write(b"marker later\n")
        self.round()
        u, monitor = self.states()
        self.assertEqual((u["ended"], monitor["count"]), ("matched", 1))

    def test_missing_then_same_file_returns_without_replay(self):
        self.setup_watches("returned")
        old = self.path.with_suffix(".old")
        self.path.rename(old)
        self.round()
        old.rename(self.path)
        self.round()
        u, monitor = self.states()
        self.assertEqual((u["ended"], u["pos"], monitor["count"]), (None, 64, 0))
        with self.path.open("ab") as out:
            out.write(b"marker later\n")
        self.round()
        u, monitor = self.states()
        self.assertEqual((u["ended"], monitor["count"]), ("matched", 1))

    def test_changed_boundary_during_scan_is_not_committed(self):
        self.setup_watches("raced")
        u, _ = self.states()
        def replace(path, pos, matches):
            self.path.rename(self.path.with_suffix(".old"))
            self.path.write_bytes(b"marker replacement\n")
            return 3, "marker", "marker"
        self.assertEqual(loop.scan_tracked(str(self.path), u["pos"], ["marker"], u["anchor"], replace),
                         (u["pos"], None, None, u["anchor"]))
        self.round()
        self.assertEqual(self.states()[0]["ended"], "matched")
