import contextlib
import fcntl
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

    def finish(self, expected, kind="job", item="1"):
        end = time.monotonic() + 10
        while True:
            self.tick()
            text = self.cli(kind, "show", item)
            if expected in text:
                return text
            self.assertLess(time.monotonic(), end, text)
            time.sleep(0.1)

    def live(self):
        with eng.data() as db:
            loop.value(db, "mode", "live")

    def wake_round(self, state="idle"):
        view = dict(state=state, since=time.time(), used=0, session="one", name="ada")
        with patch("loop.signs", return_value=({"%1": view}, {"%1": {"ada"}})), \
                patch("window.seats", return_value=lambda pid: (None, 0)), \
                patch("loop.look", side_effect=lambda m, seat: view if m.get("pane") == "%1" else None), \
                patch("window.server", return_value=None):
            loop.one_round()

    def external(self, can_answer=True):
        cfg = eng.team()
        cfg["members"]["ada"].update(state=["state"], send=["send"])
        if can_answer:
            cfg["members"]["ada"]["answer_send"] = ["answer"]
        eng.config("lead", json.dumps(cfg))

    def test_job_wake_retries_busy_with_only_the_fixed_answer_line(self):
        self.gate()
        self.external()
        self.live()
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.cli("job", "run", "--eta", "1m", "--name", "job label", "--", sys.executable, "-c", "print('job output')")
        self.finish("Exit   0")
        with patch("loop._run_cmd", side_effect=[(2, "busy", "", None), (0, "typed", "", None)]) as run:
            self.wake_round("busy")
            run.assert_not_called()
            self.wake_round()
            self.wake_round()
            self.wake_round()
        self.assertEqual([c.args[:2] for c in run.call_args_list],
                         [(["answer"], loop.line(loop.NEXT, "ada") + "\n")] * 2)
        self.assertNotIn("job label", eng.next_task("ben"))
        out = eng.next_task("ada")
        self.assertIn("job label", out)
        self.assertIn(f"YOUR TASK\nTask {task} ", out)
        self.assertIn("job output", self.cli("job", "log", "1"))

    def test_log_monitor_wakes_once_in_live_and_skips_consumed_messages(self):
        path = Path(self.dir, "sample.log")
        self.cli("monitor", "add", "--every", "10s", "--log", str(path), "--match", "ready")
        self.live()
        path.write_text("ready sample\n")
        self.tick(11)
        with path.open("a") as log:
            log.write("ready again\n")
        self.tick(22)
        with patch("window.type_line", side_effect=lambda cfg, pane, text, before_enter: before_enter()) as typed:
            for mode in ("dry", "off"):
                loop.mode("lead", mode)
                self.wake_round()
            typed.assert_not_called()
            self.live()
            self.wake_round()
            self.wake_round()
            self.assertEqual([c.args[1:] for c in typed.call_args_list], [("%1", loop.line(loop.NEXT, "ada"))])
            out = eng.next_task("ada")
            self.assertIn("ready sample", out)
            self.assertIn("ready again", out)
            with path.open("a") as log:
                log.write("ready once more\n")
            self.tick(33)
            self.assertIn("ready once more", eng.next_task("ada"))
            self.wake_round()
            typed.assert_called_once()
        with path.open("a") as log:
            log.write("ready for a new wake\n")
        self.tick(44)
        with patch("window.type_line", side_effect=["draft in the pane", None]) as typed:
            self.wake_round()
            self.wake_round()
            self.wake_round()
        self.assertEqual([c.args[1:] for c in typed.call_args_list], [("%1", loop.line(loop.NEXT, "ada"))] * 2)
        self.assertIn("ready for a new wake", eng.next_task("ada"))

    def test_command_monitor_and_failure_wake_but_disabled_wakes_do_not(self):
        self.gate()
        self.external()
        self.live()
        fixed = loop.line(loop.NEXT, "ada") + "\n"
        with patch("loop.invoke_send", return_value=(True, "typed")) as send:
            self.cli("monitor", "add", "--every", "10s", "--max-runs", "1", "--wake-match", "signal", "--",
                     sys.executable, "-c", "print('signal')")
            self.tick(11)
            self.finish("Exit   0", "monitor")
            self.wake_round()
            self.assertIn("monitor 1", eng.next_task("ada"))
            self.cli("job", "run", "--eta", "1m", "--", sys.executable, "-c", "raise SystemExit(5)")
            self.finish("Exit   5", item="2")
            self.wake_round()
            self.assertIn("exit 5", eng.next_task("ada"))
        self.assertEqual([c.args[:2] for c in send.call_args_list], [(["answer"], fixed.strip())] * 2)

    def test_missing_answer_send_leaves_the_result_for_manual_next(self):
        self.gate()
        self.external(can_answer=False)
        self.live()
        self.cli("job", "run", "--eta", "1m", "--", sys.executable, "-c", "pass")
        self.finish("Exit   0")
        with patch("loop.invoke_send") as send, patch("window.type_line") as typed:
            self.wake_round()
        send.assert_not_called()
        typed.assert_not_called()
        self.assertIn("job 1", eng.next_task("ada"))

    def test_interrupted_answer_send_leaves_the_result_without_replaying_the_wake(self):
        self.gate()
        self.external()
        self.live()
        self.cli("job", "run", "--eta", "1m", "--", sys.executable, "-c", "pass")
        self.finish("Exit   0")
        def alert(text, key):
            with eng.data() as db:
                loop.process_notice(db, "ada", text, key)
                return loop.value(db, "timed_wakes")["ada"]

        with eng.data() as db:
            pending = loop.value(db, "timed_wakes")["ada"]
        self.assertEqual(alert("before claim", "one"), pending)
        with patch("loop.run_send") as send:
            self.wake_round()
        send.assert_called_once()
        with patch("loop.invoke_send", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                loop.run_send(*send.call_args.args)
        self.assertIsNone(alert("outside AEM", "two"))
        with patch("loop.invoke_send", return_value=(True, "typed")) as invoke:
            self.wake_round()
            invoke.assert_not_called()
            first, second = eng.next_task("ada"), eng.next_task("ada")
            for text in ("job 1", "before claim", "outside AEM"):
                self.assertEqual(first.count(text), 1)
                self.assertNotIn(text, second)
            self.assertEqual(alert("another command", "three"), loop.TIMED_WAKE + "process three")
            self.wake_round()
            self.wake_round()
            invoke.assert_called_once()
            self.assertEqual(invoke.call_args.args[:2], (["answer"], loop.line(loop.NEXT, "ada")))
        self.assertIn("another command", eng.next_task("ada"))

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
        self.cli("job", "run", "--eta", "1m", "--stdin", "--in", "1h", body="echo hello\n")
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
        self.cli("job", "run", "--eta", "1m", "--", sys.executable, "-V")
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
        self.cli("job", "run", "--eta", "1m", "--machine", "bench", "--", sys.executable, "-c", "print('finished')")
        self.live()
        self.tick()
        self.finish("Exit   0")
        self.assertIn("finished", self.cli("job", "log", "1"))
        self.assertIn("Runs   1", self.cli("job", "show", "1"))
        self.assertNotIn("bench", self.used())
        self.assertIsNone(eng.status()["machines"]["bench"]["task"])

    def test_noisy_job_caps_the_log_and_still_matches_discarded_output(self):
        self.gate()
        self.live()
        code = ("import os, time\n"
                "for _ in range(384): os.write(1, b'x' * 8192)\n"
                "os.write(2, b'late-')\n"
                "time.sleep(0.2)\n"
                "os.write(2, b'signal\\n')\n")
        self.cli("monitor", "add", "--every", "10s", "--max-runs", "1", "--timeout", "5s",
                 "--wake-match", "late-signal", "--", sys.executable, "-c", code)
        self.tick(11)
        self.finish("Exit   0", "monitor")
        with eng.data() as db:
            path = Path(TimedRepo(db).get(1)["last"]["log"])
        log = path.read_bytes()
        self.assertEqual(len(log), 1 << 20)
        self.assertEqual(log.count(b"[AEM: log truncated"), 1)
        self.assertNotIn(b"late-signal", log)
        self.assertIn("[AEM: log truncated", self.cli("monitor", "log", "1"))
        self.assertIn("monitor 1", eng.next_task("ada"))

    def test_exact_log_limit_does_not_truncate_or_match_the_marker(self):
        self.gate()
        self.live()
        for item, extra in ((1, 0), (2, 1)):
            code = f"import sys; sys.stdout.buffer.write(b'x' * ((1 << 20) + {extra}))"
            self.cli("monitor", "add", "--every", "10s", "--max-runs", "1", "--wake-match", "log truncated", "--",
                     sys.executable, "-c", code)
            self.tick(11)
            self.finish("Exit   0", "monitor", item=str(item))
            with eng.data() as db:
                path = Path(TimedRepo(db).get(item)["last"]["log"])
            log = path.read_bytes()
            self.assertEqual(len(log), 1 << 20)
            self.assertEqual(log.count(b"[AEM: log truncated"), extra)
            self.assertNotIn(f"monitor {item}", eng.next_task("ada"))

    def test_archive_list_is_lead_only_and_lists_only_old_settled_artifacts(self):
        now = time.time()
        old = now - 8 * 86400
        with eng.data() as db:
            repo = TimedRepo(db)

            def attempt(item, name, ended, result="finished", due=None):
                base = Path(eng.folder(), "jobs", str(item), name)
                base.parent.mkdir(parents=True, exist_ok=True)
                artifacts = [base.with_suffix(suffix) for suffix in (".log", ".lock", ".exit", ".sh")]
                for path in artifacts:
                    path.write_text("fixture")
                repo.start(repo.get(item), old - 1, name, str(artifacts[0]))
                if ended is not None:
                    repo.finish(repo.get(item), ended, 0, result, due, False)
                return artifacts

            job = repo.add("job", "sample", "ada", old - 1, {})
            archived_job = attempt(job, "settled", old, due=old)
            current = attempt(job, "running", None)
            monitor = repo.add("monitor", "sample", "ada", old - 1, {})
            archived_monitor = attempt(monitor, "completed", old)
            unsure = repo.add("job", "sample", "ada", old - 1, {})
            uncertain = attempt(unsure, "lost", old, result="wrapper lost")
            fresh = repo.add("job", "sample", "ada", old - 1, {})
            recent = attempt(fresh, "recent", now)
            repeat = repo.add("job", "sample", "ada", old - 1, {})
            latest_open = attempt(repeat, "latest", old, due=now)

        with self.assertRaisesRegex(SystemExit, "only lead"):
            self.cli("job", "archive-list")
        rows = json.loads(self.cli("job", "archive-list", who="lead"))
        self.assertEqual({(r["kind"], r["item"]) for r in rows}, {("job", job), ("monitor", monitor)})
        self.assertEqual({p for r in rows for p in r["files"]}, set(map(str, archived_job + archived_monitor)))
        self.assertEqual({r["item"] for r in json.loads(self.cli("job", "archive-list", str(job), who="lead"))}, {job})
        with archived_job[1].open("rb") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            self.assertEqual({r["item"] for r in json.loads(self.cli("job", "archive-list", who="lead"))}, {monitor})
        for path in archived_job + current + archived_monitor + uncertain + recent + latest_open:
            self.assertEqual(path.read_text(), "fixture")

    def test_file_missing_and_changed(self):
        self.gate()
        f = Path(self.dir, "script")
        f.write_text("#!/bin/sh\necho before\n")
        f.chmod(0o700)
        self.cli("job", "run", "--eta", "1m", "--file", str(f))
        f.write_text("#!/bin/sh\necho after\n")
        self.live()
        self.finish("Exit   0")
        self.assertIn("changed", self.cli("job", "show", "1"))
        self.assertIn("after", self.cli("job", "log", "1"))
        self.cli("job", "run", "--eta", "1m", "--file", str(f))
        f.rename(f.with_suffix(".moved"))
        self.tick()
        self.assertIn("missing", self.cli("job", "show", "2"))


    def test_re_adoption_and_cancel(self):
        self.gate()
        self.live()
        self.cli("job", "run", "--eta", "1m", "--timeout", "6s", "--", sys.executable, "-c", "import time; time.sleep(10)")
        self.tick()
        self.runner = loop.JobRunner(eng.folder(), loop.timed_notice, loop.machine_blocked)
        self.tick()
        self.assertIn("running", self.cli("job", "list"))
        self.cli("job", "cancel", "1")
        self.finish("cancelled")

    def test_timeout_and_match(self):
        self.gate()
        self.live()
        self.cli("job", "run", "--eta", "1m", "--timeout", "1s", "--",
                 sys.executable, "-c", "import time; print('signal', flush=True); time.sleep(10)")
        self.finish("timed out")
        self.assertIn("timed out", eng.next_task("ada"))

    def test_script_and_machine_retry(self):
        self.gate()
        self.live()
        task = self.add(machines=["bench"])
        self.gets("ben", task)
        self.cli("job", "run", "--eta", "1m", "--machine", "bench", "--stdin", body="echo ready")
        self.tick()
        self.assertIn("waiting", self.cli("job", "list"))
        self.done("ben", task)
        self.finish("Exit   0")
        self.assertIn("ready", self.cli("job", "log", "1"))

    def test_disabled_gate_and_invalid_triggers(self):
        for argv in (("job", "run", "--eta", "1m", "--", sys.executable, "-V"),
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
        self.cli("job", "run", "--eta", "1m", "--", sys.executable, "-V")
        self.live()
        eng.out("lead", "ada", "away")
        self.tick()
        self.assertIn("waiting", self.cli("job", "list"))
        eng.out("lead", "ada", "")
        self.finish("Exit   0")

    def test_file_must_be_regular(self):
        self.gate()
        with self.assertRaisesRegex(SystemExit, "regular file"):
            self.cli("job", "run", "--eta", "1m", "--file", self.dir)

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
        self.cli("job", "run", "--eta", "1m", "--machine", "bench", "--", sys.executable, "-V")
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
        self.cli("job", "run", "--eta", "1m", "--name", "sample\x1b[2J", "--", sys.executable, "-c", "print('\\x1b[2J')")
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
