"""Tests for optional member send commands, dry-mode wording, job-file first line, bounds, and stand-in lifecycle."""
import json, os, stat, subprocess, sys, time, unittest
from unittest import mock

from test_eng import Case, eng
import loop, window

FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_member.py")


class SendConfigAndNext(Case):
    def test_config_validates_send_field(self):
        cfg = eng.team()
        cfg["members"]["ada"]["send"] = ["/bin/echo", "started"]
        eng.config("lead", json.dumps(cfg))
        self.assertEqual(eng.team()["members"]["ada"]["send"], ["/bin/echo", "started"])

        for bad in ("not-a-list", [], [123], [""]):
            cfg = eng.team()
            cfg["members"]["ada"]["send"] = bad
            self.no("send", eng.config, "lead", json.dumps(cfg))

    def test_next_first_line_has_job_file_and_report_command(self):
        job = os.path.join(self.dir, "task1-job.md")
        with open(job, "w") as f:
            f.write("Do the job.\n")
        a = self.add("job with file", job=job)
        out = eng.next_task("ada")
        lines = out.splitlines()
        self.assertRegex(
            lines[0],
            rf"^Read {job} and report with: python3 .*eng\.py report --dir .* --from ada {a} DONE \"<one line>\" --file <report file>$",
        )
        self.assertIn(f"YOUR TASK\nTask {a} ", out)
        self.assertIn(f"Job: {job}", out)

        b = self.add("job without file")
        out_b = eng.next_task("ben")
        self.assertEqual(out_b.splitlines()[0], "YOUR TASK")
        self.assertNotIn("Read ", out_b.splitlines()[0])


class SendLoop(Case):
    def setUp(self):
        super().setUp()
        self.now, self.jumped = time.time(), 0
        self.real_mono = time.monotonic
        for what, new in ((("time.time",), lambda: self.now), (("time.monotonic",), lambda: self.now - self.jumped)):
            p = mock.patch(*what, new); p.start(); self.addCleanup(p.stop)

    def script(self, name, body):
        p = os.path.join(self.dir, name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)
        return p

    def state_cmd(self, text):
        return [sys.executable, "-c", f"print({text!r})"]

    def round(self, later=0):
        self.now += later
        with eng.data() as db:
            last = eng.col(db, "SELECT coalesce(max(id), 0) FROM notice")[0]
        loop.one_round()
        with eng.data() as db:
            return [dict(r) for r in db.execute("SELECT * FROM notice WHERE id > ? ORDER BY id", (last,))]

    def read_text(self, path):
        with open(path) as f:
            return f.read()

    def log(self):
        p = os.path.join(eng.folder(), "loop.log")
        return self.read_text(p) if os.path.exists(p) else ""

    def set_member(self, who, **fields):
        cfg = eng.team()
        cfg["members"][who].pop("pane", None)
        cfg["members"][who].update(fields)
        eng.config("lead", json.dumps(cfg))

    def clear_sender(self):
        hit = os.path.join(self.dir, "clear-lines")
        answer = self.script("answer.sh", f"cat >> {hit}; echo typed")
        self.set_member("ada", state=self.state_cmd("idle 430000 90.0"), send=["false"], answer_send=[answer])
        loop.mode("lead", "live")
        return hit

    def save_for_clear(self):
        with eng.data() as db:
            loop.value(db, "saved", {"ada": {"at": self.now, "file": self.file}})

    def verified_sender(self):
        hit = self.clear_sender()
        asked = loop.asked
        self.history = dict(session="original", user_prompt=True, asked=self.now - 1)
        probe = mock.patch("loop.asked", lambda cmd: dict(asked(cmd), **self.history))
        probe.start()
        self.addCleanup(probe.stop)
        return hit

    def observe_reset(self):
        # Replay the original episode after observing a verified replacement.
        with mock.patch.dict(self.history, session="replacement", user_prompt=False, session_started_at=self.now + 1):
            self.round(60)
        with eng.data() as db:
            entry = loop.value(db, "clear_contexts")["ada"]
            self.assertEqual(entry["confirmed"], entry["typed"])

    def clear_warnings(self):
        with eng.data() as db:
            return eng.col(db, "SELECT text FROM notice WHERE mark = 'NOW' AND text LIKE '%nothing came of it%/clear%'")

    def test_sent_clear_stays_confirmed_after_context_grows_again(self):
        hit = self.verified_sender()
        self.save_for_clear()
        self.round()
        self.assertEqual(self.read_text(hit).splitlines(), ["/clear"])

        self.set_member("ada", state=self.state_cmd("idle 0 90.0"))
        self.observe_reset()
        self.assertEqual(eng.status()["states"]["ada"]["used"], 0)
        self.set_member("ada", state=self.state_cmd("idle 430000 90.0"))
        self.save_for_clear()
        self.round(loop.TELL)
        self.assertEqual(self.clear_warnings(), [])
        self.assertEqual(self.read_text(hit).splitlines(), ["/clear"])

    def test_verified_direct_clear_stays_confirmed_through_next_task(self):
        hit = self.verified_sender()
        self.history["cache_ends"] = self.now + 540

        def finish_task():
            task = self.add(only=["ada"])
            self.gets("ada", task)
            self.now += 1
            os.utime(self.file, (self.now, self.now))
            self.done("ada", task)
            until = time.strftime("%H:%M", time.localtime(self.now + 1800))
            eng.idle_ok("lead", "ada", until, "wait for work")

        finish_task()
        self.round()
        self.assertEqual(self.read_text(hit).splitlines(), ["/clear"])
        self.observe_reset()
        finish_task()
        self.round(loop.TELL)
        self.assertEqual(self.clear_warnings(), [])
        self.assertEqual(self.read_text(hit).splitlines(), ["/clear"])

    def test_sent_clear_with_no_progress_still_warns_once(self):
        hit = self.clear_sender()
        self.save_for_clear()
        self.round()
        self.set_member("ada", state=self.state_cmd("idle ? 90.0"))
        self.round(60)
        other = self.add(only=["ben"])
        self.gets("ben", other)
        self.done("ben", other)
        self.set_member("ada", state=self.state_cmd("idle 430000 90.0"))
        self.save_for_clear()
        self.round(loop.TELL - 61)
        self.assertEqual(self.clear_warnings(), [])
        self.round(1)
        self.round(60)
        self.assertEqual(len(self.clear_warnings()), 1)
        self.assertEqual(self.read_text(hit).splitlines(), ["/clear"])

    def test_confirmed_clear_does_not_hide_a_later_failed_clear(self):
        hit = self.verified_sender()
        self.save_for_clear()
        self.round()
        self.set_member("ada", state=self.state_cmd("idle 0 90.0"))
        self.observe_reset()
        self.set_member("ada", state=self.state_cmd("busy 430000 90.0"))
        self.round(5)
        self.set_member("ada", state=self.state_cmd("idle 430000 90.0"))
        self.round(5)
        self.save_for_clear()
        self.round()
        self.assertEqual(self.read_text(hit).splitlines(), ["/clear", "/clear"])
        self.now += loop.TELL
        self.save_for_clear()
        self.round()
        self.assertEqual(len(self.clear_warnings()), 1)

    def test_state_member_never_gets_save_clear_or_rename(self):
        hit = os.path.join(self.dir, "hit")
        snd = self.script("snd.sh", f"cat >> {hit}; echo started")
        self.set_member("ada", state=self.state_cmd("idle 300000 90.0"), send=[snd], context=100_000)
        with eng.data() as db:
            loop.value(db, "saved", {"ada": dict(at=self.now + 10, file=self.file)})
            loop.value(db, "shuffled", self.now)
        loop.mode("lead", "live")
        got = self.round() + self.round(200)
        self.assertFalse(os.path.exists(hit))
        bad = [n for n in got if n["types"] in (loop.SAVE, loop.CLEAR, loop.RENAME)
               or any(w in n["text"] for w in (" save ", "/clear", "/rename", "handoff is saved", "its limit is"))]
        self.assertEqual(bad, [])

    def test_dry_mode_logs_would_send_vs_now_for_state_alone(self):
        hit = os.path.join(self.dir, "hit")
        snd = self.script("snd.sh", f"cat >> {hit}; echo started")
        self.set_member("ada", state=self.state_cmd("idle 0 90.0"), send=[snd])
        self.set_member("ben", state=self.state_cmd("idle 0 90.0"))
        a = self.add(only=["ada"])
        b = self.add(only=["ben"])
        self.round()
        got = self.round(130)
        self.assertFalse(os.path.exists(hit))
        lg = self.log()
        self.assertIn(f"WOULD send to ada task {a}:", lg)
        self.assertNotIn("WOULD type to ada", lg)
        self.assertIn(f"ben task {b}: AEM types only to Claude Code", lg)
        self.assertNotIn("WOULD type to ben", lg)
        self.assertNotIn("WOULD send to ben", lg)
        # Same story in live for state-alone member.
        loop.mode("lead", "live")
        self.round(10)
        self.assertTrue(os.path.exists(hit))
        self.assertIn(f"SENT to ada task {a}:", self.log())

    def test_send_success_and_never_sends_same_job_twice(self):
        hit = os.path.join(self.dir, "hit")
        snd = self.script("snd.sh", f"cat >> {hit}; echo started")
        self.set_member("ada", state=self.state_cmd("idle 0 90.0"), send=[snd])
        a = self.add(only=["ada"])
        self.assertIn("It sends to ada", loop.mode("lead", "live"))
        self.round()
        self.assertEqual(self.read_text(hit).splitlines(), [loop.line("next", "ada")])
        self.round(130)
        self.assertEqual(self.read_text(hit).splitlines(), [loop.line("next", "ada")])
        # Same episode: never sends again, raises NOW after TELL.
        self.assertEqual(self.round(60), [])
        got = self.round(250)
        self.assertEqual(len(self.read_text(hit).splitlines()), 1)
        self.assertTrue(any(n["mark"] == "NOW" and "nothing came of it" in n["text"] for n in got), got)
        # New idle episode for the same task: never sends again, raises NOW.
        self.set_member("ada", state=self.state_cmd("busy 0 90.0"), send=[snd])
        self.round(10)
        self.set_member("ada", state=self.state_cmd("idle 0 90.0"), send=[snd])
        got = self.round(10)
        self.assertTrue(any(n["mark"] == "NOW" and "not sent again" in n["text"] for n in got), got)
        self.round(130)
        self.assertEqual(len(self.read_text(hit).splitlines()), 1)

    def test_send_never_sends_to_member_who_already_has_running_task(self):
        hit = os.path.join(self.dir, "hit")
        snd = self.script("snd.sh", f"cat >> {hit}; echo started")
        self.set_member("ada", state=self.state_cmd("idle 0 90.0"), send=[snd])
        a = self.add(only=["ada"])
        eng.next_task("ada")  # ada already has task a RUNNING
        loop.mode("lead", "live")
        self.round()
        self.round(130)
        self.assertFalse(os.path.exists(hit))
        got = self.round(180)
        self.assertFalse(os.path.exists(hit))
        self.assertTrue(any(n["mark"] == "NOW" and "idle for 5 min with a task, and no report" in n["text"] for n in got), got)

    def test_send_nonzero_exits_raise_now_and_retry_on_new_episode(self):
        cases = ((2, "busy"), (3, "no quota"), (4, "pane gone"), (5, "not cleared"))
        for rc, msg in cases:
            self.new_team(f"rc{rc}")
            calls = os.path.join(self.dir, f"calls-{rc}")
            snd = self.script(f"snd-{rc}.sh", f"echo x >> {calls}; echo '{msg}'; exit {rc}")
            self.set_member("ada", state=self.state_cmd("idle 0 90.0"), send=[snd])
            self.add(only=["ada"])
            loop.mode("lead", "live")
            got = self.round()
            self.assertTrue(any(n["mark"] == "NOW" and msg in n["text"] for n in got), (rc, got))
            self.assertEqual(len(self.read_text(calls).splitlines()), 1)
            # Same episode does not spam send again.
            self.round(60)
            self.round(130)
            self.assertEqual(len(self.read_text(calls).splitlines()), 1)

        # Missing executable raises NOW.
        self.new_team("missing")
        self.set_member("ada", state=self.state_cmd("idle 0 90.0"), send=["/no/such/send/cmd"])
        self.add(only=["ada"])
        loop.mode("lead", "live")
        got = self.round()
        self.assertTrue(any(n["mark"] == "NOW" and "send failed" in n["text"] for n in got), got)

        # After a failed send (busy), a new episode retries and succeeds.
        self.new_team("retry")
        flag = os.path.join(self.dir, "ok")
        snd = self.script("retry.sh", f"if [ -f {flag} ]; then echo started; exit 0; fi; echo busy; exit 2")
        self.set_member("ada", state=self.state_cmd("idle 0 90.0"), send=[snd])
        self.add(only=["ada"])
        loop.mode("lead", "live")
        got = self.round()
        self.assertTrue(any(n["mark"] == "NOW" and "busy" in n["text"] for n in got))
        with open(flag, "w") as f:
            f.write("1")
        self.set_member("ada", state=self.state_cmd("busy 0 90.0"), send=[snd])
        self.round(10)
        self.set_member("ada", state=self.state_cmd("idle 0 90.0"), send=[snd])
        self.assertNotIn("SENT to ada", self.log())
        self.round(10)
        self.assertIn("SENT to ada task 1:", self.log())

    def test_send_timeout_bounds_call_and_kills_children(self):
        marker = os.path.join(self.dir, "survived")
        snd = self.script("hang.sh", f"(sleep 10; echo oops > {marker}) & wait")
        self.set_member("ada", state=self.state_cmd("idle 0 90.0"), send=[snd])
        self.add(only=["ada"])
        loop.mode("lead", "live")
        t0 = self.real_mono()
        with mock.patch("loop.SEND_TIMEOUT", 1):
            got = self.round()
        elapsed = self.real_mono() - t0
        self.assertLess(elapsed, 4.0)
        self.assertTrue(any(n["mark"] == "NOW" and "timed out" in n["text"] for n in got), got)
        time.sleep(0.3)
        self.assertFalse(os.path.exists(marker))


class SendStandIn(Case):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, HOME=self.dir); p.start(); self.addCleanup(p.stop)
        self.addCleanup(self.tmux, "kill-server")
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "90", "-y", "30", "cat")
        self.settings(lambda c: [m.pop("pane", None) for m in c["members"].values()])

    def tmux(self, *a):
        r = subprocess.run(["tmux", "-S", os.path.join(self.dir, "own"), *a], capture_output=True, text=True, timeout=20)
        return r.stdout.strip()

    def settings(self, change):
        cfg = eng.team(); cfg["meta"]["tmux"] = os.path.join(self.dir, "own"); change(cfg)
        for who, m in cfg["members"].items():             # who has no window in a test isn't expected
            if who != "ada" and not m.get("pane") and not m.get("state"): m["out"] = "no window"
            elif m.get("out") == "no window": del m["out"]
        eng.config("lead", json.dumps(cfg))

    def until(self, f, msg="nothing came"):
        end = time.monotonic() + 20
        while not f():
            self.assertLess(time.monotonic(), end, msg); time.sleep(0.05)

    def claude_window(self, name):
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-e", f"HOME={self.dir}", sys.executable, FAKE, name)
        self.until(lambda: "status" in self.tmux("capture-pane", "-p", "-t", pane))
        return pane

    def ext_window(self, name, **env):
        extra = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-e", f"HOME={self.dir}", *extra, sys.executable, FAKE, name, "--external")
        self.until(lambda: os.path.exists(os.path.join(self.dir, name + ".state")))
        return pane

    def make_ext_scripts(self, name, pane):
        sock = os.path.join(self.dir, "own")
        st_file = os.path.join(self.dir, name + ".state")
        st = os.path.join(self.dir, f"state-{name}.py")
        with open(st, "w") as f:
            f.write(
                f"import os, subprocess\n"
                f"r = subprocess.run(['tmux', '-S', {sock!r}, 'display-message', '-p', '-t', {pane!r}, '#{{pane_id}}'], capture_output=True, text=True)\n"
                f"if r.returncode != 0 or not os.path.exists({st_file!r}): print('gone 0 ?')\n"
                f"else: print(open({st_file!r}).read().strip())\n"
            )
        snd = os.path.join(self.dir, f"send-{name}.py")
        with open(snd, "w") as f:
            f.write(
                f"import subprocess, sys, time\n"
                f"line = sys.stdin.read().strip()\n"
                f"def read_st(): return subprocess.run([sys.executable, {st!r}], capture_output=True, text=True).stdout.strip().split()\n"
                f"w = read_st()\n"
                f"if not w or w[0] == 'gone': print('pane gone'); sys.exit(4)\n"
                f"if w[2] != '?' and float(w[2]) < 1: print('no quota'); sys.exit(3)\n"
                f"if w[0] != 'idle': print('busy'); sys.exit(2)\n"
                f"tmux = lambda *a: subprocess.run(['tmux', '-S', {sock!r}, *a], capture_output=True, text=True)\n"
                f"tmux('send-keys', '-t', {pane!r}, '-l', '/clear'); time.sleep(0.05); tmux('send-keys', '-t', {pane!r}, 'Enter')\n"
                f"for _ in range(40):\n"
                f"    time.sleep(0.05)\n"
                f"    w = read_st()\n"
                f"    if w[:2] == ['idle', '0']: break\n"
                f"if w[:2] != ['idle', '0']: print('not cleared'); sys.exit(5)\n"
                f"tmux('send-keys', '-t', {pane!r}, '-l', line); time.sleep(0.05); tmux('send-keys', '-t', {pane!r}, 'Enter')\n"
                f"print('started')\n"
            )
        return [sys.executable, st], [sys.executable, snd]

    def read_text(self, path):
        with open(path) as f:
            return f.read()

    def test_external_standin_full_lifecycle_ready_start_done_next(self):
        pane = self.ext_window("ada", TOKENS="12000")
        st_cmd, snd_cmd = self.make_ext_scripts("ada", pane)
        self.settings(lambda c: c["members"]["ada"].update(pane=pane, state=st_cmd, send=snd_cmd, context=10000))   # over its limit: no next task before the clear

        job1 = os.path.join(self.dir, "job1.md")
        job2 = os.path.join(self.dir, "job2.md")
        with open(job1, "w") as f:
            f.write("first task instructions\n")
        with open(job2, "w") as f:
            f.write("second task instructions\n")
        t1 = self.add("first job", job=job1, only=["ada"])
        t2 = self.add("second job", job=job2, only=["ada"])

        loop.mode("lead", "live")
        loop.one_round()

        # Stand-in executes eng next -> reads job1 -> runs eng report 1 DONE -> returns to idle 50000.
        self.until(lambda: self.task(t1)["state"] == "DONE", "task 1 did not finish")
        self.until(lambda: self.read_text(os.path.join(self.dir, "ada.state")).startswith("idle 50000"), "ada not idle after t1")
        # Task 2 must stay READY until the loop clears and sends it.
        self.assertEqual(self.task(t2)["state"], "READY")

        # Next episode: loop sees idle 50000, sends /clear -> idle 0 -> Run: eng next -> task 2 DONE.
        loop.one_round()
        self.until(lambda: self.task(t2)["state"] == "DONE", "task 2 did not finish")

        got = self.read_text(os.path.join(self.dir, "ada.got")).splitlines()
        self.assertEqual(got.count("/clear"), 2)
        self.assertEqual(got.count(loop.line("next", "ada")), 2)
        lg = self.read_text(os.path.join(self.team, "loop.log"))
        self.assertIn(f"SENT to ada task {t1}:", lg)
        self.assertIn(f"SENT to ada task {t2}:", lg)
        self.assertNotIn("NOW ", lg)

    def test_send_runs_concurrently_without_blocking_other_members_or_db(self):
        # ada is Claude; ben has a slow send (1.5s); cleo has a fast send (0.05s).
        ada_pane = self.claude_window("ada")
        slow_start = os.path.join(self.dir, "slow-start.t")
        slow_log = os.path.join(self.dir, "slow.t")
        fast_log = os.path.join(self.dir, "fast.t")
        slow_py = os.path.join(self.dir, "slow_send.py")
        fast_py = os.path.join(self.dir, "fast_send.py")
        with open(slow_py, "w") as f:
            f.write(f"import time; open({slow_start!r}, 'w').write(str(time.time())); time.sleep(1.5); open({slow_log!r}, 'w').write(str(time.time())); print('started')\n")
        with open(fast_py, "w") as f:
            f.write(f"import time; time.sleep(0.05); open({fast_log!r}, 'w').write(str(time.time())); print('started')\n")
        idle_cmd = [sys.executable, "-c", "print('idle 0 90.0')"]
        self.settings(lambda c: (
            c["members"]["ada"].update(pane=ada_pane),
            c["members"]["ben"].update(state=idle_cmd, send=[sys.executable, slow_py]),
            c["members"]["cleo"].update(state=idle_cmd, send=[sys.executable, fast_py]),
        ))
        self.add("for ada", only=["ada"])
        self.add("for ben", only=["ben"])
        self.add("for cleo", only=["cleo"])
        loop.mode("lead", "live")

        # Check DB is NOT locked while slow send runs, and ada + cleo finish well before slow send!
        t0 = time.monotonic()
        db_ok = []
        import threading
        def probe_db():
            self.until(lambda: os.path.exists(slow_start))
            t_start = time.monotonic()
            with eng.data():             # takes the write lock
                pass
            eng.status()
            db_ok.append((time.monotonic() - t_start, time.time()))
        p = threading.Thread(target=probe_db)
        p.start()
        loop.one_round()
        p.join()
        total = time.monotonic() - t0

        # Each process can count its monotonic clock from another zero, so these are wall clock times.
        slow_began, slow_end, fast_end = (float(self.read_text(p)) for p in (slow_start, slow_log, fast_log))
        self.assertLess(fast_end - slow_began, 0.8)
        self.assertGreater(slow_end - fast_end, 0.7)
        self.assertLess(total, 3.0)
        self.assertTrue(db_ok and db_ok[0][0] < 0.3 and db_ok[0][1] < slow_end, f"DB blocked during send: {db_ok}")
        self.until(lambda: os.path.exists(os.path.join(self.dir, "ada.got")))
        self.assertEqual(self.read_text(os.path.join(self.dir, "ada.got")).splitlines(), [loop.line("next", "ada")])


if __name__ == "__main__":
    unittest.main()
