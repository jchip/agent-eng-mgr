import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from unittest.mock import patch

from test_eng import Case, eng
import dash
import loop
from store.timed import TimedRepo


class Timed(Case):
    def cli(self, *args, who="ada", body=""):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch("sys.stdin", io.StringIO(body)):
            eng.main([args[0], "--from", who, *args[1:]])
        return out.getvalue()

    def gate(self, refuse=False):
        cfg = eng.team()
        gate = Path(self.dir, "gate.py")
        gate.write_text("import sys, os\n" + ("sys.exit(126)" if refuse else "os.execvp(sys.argv[1], sys.argv[1:])"))
        cfg["meta"]["shell_gate"] = [sys.executable, str(gate)]
        eng.config("lead", json.dumps(cfg))

    def setUp(self):
        super().setUp()
        self.runner = loop.JobRunner(eng.folder(), loop.timed_notice, loop.machine_blocked)
        self.addCleanup(self.reap, self.runner)

    def reap(self, runner):
        for child in runner.children:
            child.wait(timeout=10)

    def tick(self, advance=0):
        loop.run_timed(time.time() + advance, self.runner)

    def monitor(self):
        with eng.data() as db:
            return TimedRepo(db).get(1, "monitor")

    def finish(self, expected, kind="job"):
        end = time.monotonic() + 10
        while True:
            self.tick()
            text = self.cli(kind, "show", "1")
            if expected in text:
                return text
            self.assertLess(time.monotonic(), end, text)
            time.sleep(0.1)

    def live(self):
        with eng.data() as db:
            loop.value(db, "mode", "live")

    def test_schedule_pause_resume_and_single_catchup(self):
        self.cli("schedule", "add", "--every", "2m", "--name", "progress", "--max-runs", "2")
        self.cli("schedule", "pause", "1")
        self.live()
        self.tick(600)
        self.assertIn("paused", self.cli("schedule", "list"))
        self.cli("schedule", "resume", "1")
        self.tick(600)
        self.tick(601)
        self.assertIn("Runs   1", self.cli("schedule", "show", "1"))
        self.tick(750)
        self.assertIn("done", self.cli("schedule", "show", "1"))
        self.assertIn("progress", eng.next_task("ada"))

    def test_command_monitor_and_script_show_timing_in_dashboard(self):
        self.gate()
        self.cli("monitor", "add", "--every", "30s", "--name", "sample", "--", sys.executable, "-V")
        self.cli("job", "run", "--stdin", "--in", "1h", body="echo hello\n")
        view = dash.Screen(False)
        view.lines(120, 35)
        view.keys(b"\t")
        for key in (b"\r", b"\n", b"w"):
            view.keys(key)
            self.assertIsNone(view.nav.popup, key)
        view.keys(b" ")
        first = dash.plain(view.lines(120, 35))
        for part in ("Monitor", "30s", "-V", "Next run", "ada"):
            self.assertIn(part, first)
        view.keys(b"\x1b\x1b[B ")
        second = dash.plain(view.lines(120, 35))
        for part in ("Job", "1h", "Script", "echo hello"):
            self.assertIn(part, second)

    def test_dry_off_gate_and_owner(self):
        self.gate(refuse=True)
        self.cli("job", "run", "--", sys.executable, "-V")
        self.tick()
        with self.assertRaises(SystemExit):
            self.cli("job", "cancel", "1", who="ben")
        loop.mode("lead", "off")
        self.tick()
        self.assertIn("Runs   0", self.cli("job", "show", "1"))
        self.live()
        self.finish("refused")

    def test_job_runs_once_and_machine_returns(self):
        self.gate()
        self.cli("job", "run", "--machine", "bench", "--", sys.executable, "-c", "print('finished')")
        self.live()
        self.tick()
        self.finish("Exit   0")
        self.assertIn("finished", self.cli("job", "log", "1"))
        self.assertIn("Runs   1", self.cli("job", "show", "1"))
        self.assertNotIn("bench", self.used())
        self.assertIsNone(eng.status()["machines"]["bench"]["task"])

    def test_file_missing_and_changed(self):
        self.gate()
        f = Path(self.dir, "script")
        f.write_text("#!/bin/sh\necho before\n")
        f.chmod(0o700)
        self.cli("job", "run", "--file", str(f))
        f.write_text("#!/bin/sh\necho after\n")
        self.live()
        self.finish("Exit   0")
        self.assertIn("changed", self.cli("job", "show", "1"))
        self.assertIn("after", self.cli("job", "log", "1"))
        self.cli("job", "run", "--file", str(f))
        f.rename(f.with_suffix(".moved"))
        self.tick()
        self.assertIn("missing", self.cli("job", "show", "2"))


    def test_re_adoption_and_cancel(self):
        self.gate()
        self.live()
        self.cli("job", "run", "--timeout", "6s", "--", sys.executable, "-c", "import time; time.sleep(10)")
        self.tick()
        self.runner = loop.JobRunner(eng.folder(), loop.timed_notice, loop.machine_blocked)
        self.tick()
        self.assertIn("running", self.cli("job", "list"))
        self.cli("job", "cancel", "1")
        self.finish("cancelled")

    def test_timeout_and_match(self):
        self.gate()
        self.live()
        self.cli("job", "run", "--timeout", "1s", "--wake-match", "signal", "--",
                 sys.executable, "-c", "import time; print('signal', flush=True); time.sleep(10)")
        self.finish("timed out")
        self.assertIn("timed out", eng.next_task("ada"))

    def test_script_and_machine_retry(self):
        self.gate()
        self.live()
        task = self.add(machines=["bench"])
        self.gets("ben", task)
        self.cli("job", "run", "--machine", "bench", "--stdin", body="echo ready")
        self.tick()
        self.assertIn("waiting", self.cli("job", "list"))
        self.done("ben", task)
        self.finish("Exit   0")
        self.assertIn("ready", self.cli("job", "log", "1"))

    def test_disabled_gate_and_invalid_triggers(self):
        for argv in (("job", "run", "--", sys.executable, "-V"),
                     ("schedule", "add", "--every", "1s"), ("schedule", "add", "--max-runs", "0"),
                     ("schedule", "add", "--daily", "24:02")):
            with self.assertRaises(SystemExit):
                self.cli(*argv)

    def test_idle_tick_never_takes_a_write_lock(self):
        self.cli("schedule", "add", "--in", "10m")
        self.live()
        with patch("eng.data", side_effect=AssertionError("writer")):
            self.tick()

    def test_monitor_reads_log_without_holding_writer_lock(self):
        path = Path(self.dir, "sample.log").resolve()
        path.write_bytes(b"ready before request\n")
        opened = []
        original_open = os.open

        def check_unlocked(file, *args, **kwargs):
            if file in (path, str(path)):
                with contextlib.closing(sqlite3.connect(Path(self.team, "eng.db"), timeout=0)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.rollback()
                opened.append(file)
            return original_open(file, *args, **kwargs)

        self.live()
        with patch("os.open", side_effect=check_unlocked):
            self.cli("monitor", "add", "--every", "10s", "--log", str(path), "--match", "ready")
            after_registration = len(opened)
            self.tick(11)
        self.assertGreater(after_registration, 0)
        self.assertGreater(len(opened), after_registration)

    def test_expired_request_cannot_start(self):
        self.cli("schedule", "add", "--until", time.strftime("%H:%M", time.localtime(time.time() + 600)))
        self.live()
        self.tick(700)
        text = self.cli("schedule", "show", "1")
        self.assertIn("done", text)
        self.assertIn("Runs   0", text)

    def test_no_new_work_while_out(self):
        self.gate()
        self.cli("job", "run", "--", sys.executable, "-V")
        self.live()
        eng.out("lead", "ada", "away")
        self.tick()
        self.assertIn("waiting", self.cli("job", "list"))
        eng.out("lead", "ada", "")
        self.finish("Exit   0")

    def test_file_must_be_regular(self):
        self.gate()
        with self.assertRaisesRegex(SystemExit, "regular file"):
            self.cli("job", "run", "--file", self.dir)

    def test_log_monitor_skips_old_lines_and_resumes_from_offset(self):
        path = Path(self.dir, "sample.log")
        path.write_text("ready before request\n")
        self.cli("monitor", "add", "--every", "10s", "--log", str(path), "--match", "ready", "--max-runs", "2")
        self.live()
        self.tick(11)
        self.assertIn("Runs   0", self.cli("monitor", "show", "1"))
        with path.open("a") as out:
            out.write("rea")
        self.tick(21)
        with path.open("a") as out:
            out.write("dy now\n")
        self.tick(31)
        self.assertIn("ready now", self.cli("monitor", "show", "1"))
        self.assertIn("matched", eng.next_task("ada"))
        self.tick(41)
        self.assertIn("Runs   1", self.cli("monitor", "show", "1"))
        path.write_text("ready again\n")
        self.tick(51)
        self.assertIn("done", self.cli("monitor", "show", "1"))
        self.assertIn("matched", eng.next_task("ada"))

    def test_log_monitor_restores_next_scan_after_catchup(self):
        path = Path(self.dir, "sample.log")
        self.cli("monitor", "add", "--every", "10s", "--log", str(path), "--match", "ready", "--max-runs", "2")
        self.live()
        due = self.monitor()["due"]
        now = due + 95
        path.write_text("ready café\n", encoding="utf-8")
        loop.run_timed(now, self.runner)
        first = self.monitor()
        self.assertEqual((first["status"], first["count"], first["spec"]["pos"]), ("active", 1, path.stat().st_size))
        self.assertEqual((first["last"]["started"], first["last"]["ended"], first["last"]["rc"]), (now, now, 0))
        self.assertIn("ready café", first["last"]["result"])
        self.assertEqual(first["due"], due + 100)

        restarted = loop.JobRunner(eng.folder(), loop.timed_notice, loop.machine_blocked)
        loop.run_timed(now, restarted)
        self.assertEqual(self.monitor(), first)
        with path.open("ab") as out:
            out.write(b"ready again\n")
        loop.run_timed(due + 100, restarted)
        second = self.monitor()
        self.assertEqual((second["status"], second["count"], second["due"]), ("done", 2, None))
        self.assertEqual(second["spec"]["pos"], path.stat().st_size)
        self.assertIn("ready again", second["last"]["result"])
        with path.open("ab") as out:
            out.write(b"ready past limit\n")
        loop.run_timed(due + 110, restarted)
        self.assertEqual(self.monitor(), second)

    def test_log_monitor_matches_at_until(self):
        path = Path(self.dir, "sample.log")
        until = time.mktime((2000, 1, 1, 12, 0, 0, 0, 0, -1))
        with patch("cli.timed.time.time", return_value=until - 20):
            self.cli("monitor", "add", "--every", "10s", "--log", str(path), "--match", "ready", "--until", "12:00")
        self.live()
        path.write_bytes(b"ready before deadline\n")
        loop.run_timed(until - 10, self.runner)
        first = self.monitor()
        self.assertEqual((first["status"], first["count"], first["due"]), ("active", 1, until))
        with path.open("ab") as out:
            out.write(b"ready at deadline\n")
        loop.run_timed(until)
        final = self.monitor()
        self.assertEqual((final["status"], final["count"], final["due"]), ("done", 2, None))
        self.assertIn("ready at deadline", final["last"]["result"])
        with path.open("ab") as out:
            out.write(b"ready past deadline\n")
        loop.run_timed(until + 10)
        self.assertEqual(self.monitor(), final)

    def test_log_monitor_discards_scan_for_an_earlier_deadline(self):
        path = Path(self.dir, "sample.log")
        self.cli("monitor", "add", "--every", "10s", "--log", str(path), "--match", "ready")
        self.live()
        due = self.monitor()["due"]
        path.write_bytes(b"ready first\n")
        self.assertTrue(self.runner.pending(due + 10, loop.scan_log))
        loop.run_timed(due)
        first = self.monitor()
        self.assertEqual(first["due"], due + 10)
        with eng.data() as db:
            self.runner.tick(db, eng.team(), due + 10, live=True)
        self.assertEqual(self.monitor(), first)
        with path.open("ab") as out:
            out.write(b"ready second\n")
        loop.run_timed(due + 10, self.runner)
        second = self.monitor()
        self.assertEqual(second["count"], 2)
        self.assertIn("ready second", second["last"]["result"])

    def test_log_monitor_rolls_back_match_if_notification_fails(self):
        path = Path(self.dir, "sample.log")
        self.cli("monitor", "add", "--every", "10s", "--log", str(path), "--match", "ready")
        self.live()
        first = self.monitor()
        path.write_bytes(b"ready to retry\n")
        with patch.object(self.runner, "notify", side_effect=RuntimeError("notification failed")):
            with self.assertRaisesRegex(RuntimeError, "notification failed"):
                loop.run_timed(first["due"], self.runner)
        self.assertEqual(self.monitor(), first)
        loop.run_timed(first["due"])
        result = self.monitor()
        self.assertEqual(result["count"], 1)
        self.assertIn("ready to retry", result["last"]["result"])

    def test_monitor_file_cannot_be_a_command(self):
        self.gate()
        for options in (("--log", self.file), ("--match", "x"), ("--log", self.file, "--match", "x", "--", "command")):
            with self.assertRaises(SystemExit):
                self.cli("monitor", "add", "--every", "10s", *options)

    def test_lost_wrapper_retains_machine_and_warns_lead(self):
        from store.machines import MachineRepo
        self.gate()
        self.cli("job", "run", "--machine", "bench", "--", sys.executable, "-V")
        self.live()
        with eng.data() as db:
            repo = TimedRepo(db)
            MachineRepo(db).claim("bench", "one", "job", 1, time.time() + 10)
            repo.start(repo.get(1), time.time(), "test", str(Path(self.dir, "missing.log")))
        self.tick()
        self.assertIn("wrapper lost", self.cli("job", "show", "1"))
        self.assertIn("job 1", eng.status()["machines"]["bench"]["task"])
        self.assertIn("wrapper lost", self.cli("notices", who="lead"))

    def test_output_cannot_control_the_terminal(self):
        self.gate()
        self.cli("job", "run", "--name", "sample\x1b[2J", "--", sys.executable, "-c", "print('\\x1b[2J')")
        self.live()
        self.finish("Exit   0")
        for text in (self.cli("job", "show", "1"), self.cli("job", "log", "1"), eng.next_task("ada")):
            self.assertNotIn("\x1b", text)

    def test_timer_shows_request_id_and_a_useful_default_label(self):
        self.cli("schedule", "add", "--in", "5m", "--message", "check progress")
        frame = dash.plain(dash.Screen(False).lines(100, 26))
        self.assertNotIn("lead lead", frame)
        self.assertIn("Schedule #1", frame)
        self.assertIn("check progress", frame)
