"""Point 7: jam detection (lockf queues with real processes, mostly-waiting members, short-turn spinning)."""
import json, os, shutil, subprocess, sys, time, unittest
from unittest import mock

from test_loop import Loop
import eng, loop


class Jams(Loop):
    def setUp(self):
        super().setUp()
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill(); p.wait()
        super().tearDown()

    def spawn_lockf(self, lock_file, cmd):
        p = subprocess.Popen(["lockf", lock_file, *cmd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def test_real_lockf_holder_not_reported_waiter_is_and_queue_gone_tells_nothing(self):
        if not shutil.which("lockf"):
            self.skipTest("no lockf on this system")
        lock_file = os.path.join(self.dir, "build.lock")
        # 1. Without queues key in team.json, check is off
        holder = self.spawn_lockf(lock_file, ["sleep", "30"])
        time.sleep(0.2)
        waiter = self.spawn_lockf(lock_file, ["sleep", "30"])
        time.sleep(0.2)
        self.assertEqual(loop.find_queues(eng.team(), min_age=0), [])

        # 2. Configure queues pattern in team.json
        cfg = eng.team(); cfg["queues"] = [os.path.join(self.dir, "*.lock")]
        eng.config("lead", json.dumps(cfg))
        found = loop.find_queues(eng.team(), min_age=0)
        self.assertEqual(len(found), 1, found)
        self.assertEqual(found[0]["lock"], lock_file)
        self.assertEqual(found[0]["pids"], [waiter.pid])                        # holder NOT reported, waiter IS

        # 3. Low load -> goes into batch; high load -> only logged, not batched
        with mock.patch("loop.find_queues", return_value=[dict(lock=lock_file, pids=[waiter.pid], longest=400)]), \
             mock.patch("os.getloadavg", return_value=(1.0, 1.0, 1.0)), \
             mock.patch("os.cpu_count", return_value=8):
            self.round()
            with eng.data() as db:
                batch = loop.value(db, "batch") or []
            self.assertTrue(any("build.lock" in b["text"] and "second lane" in b["text"] for b in batch), batch)

        # 4. Queue gone -> stale queue item dropped, nothing told when batch time arrives
        with mock.patch("loop.find_queues", return_value=[]):
            self.assertEqual(self.round(loop.LATER), [])

        # 5. High load (>= half cores) -> only logged, not in batch
        with mock.patch("loop.find_queues", return_value=[dict(lock=lock_file, pids=[waiter.pid], longest=400)]), \
             mock.patch("os.getloadavg", return_value=(6.0, 6.0, 6.0)), \
             mock.patch("os.cpu_count", return_value=8):
            self.round(60)
            with eng.data() as db:
                batch = loop.value(db, "batch") or []
            self.assertFalse(any("build.lock" in b["text"] for b in batch), batch)
            self.assertIn("QUEUE ok:", self.log())

        # 6. Stop waiter -> real find_queues returns empty ("queue gone")
        waiter.terminate(); waiter.wait(timeout=5)
        self.assertEqual(loop.find_queues(eng.team(), min_age=0), [])

    def test_member_mostly_waits_and_waits_ok_only_logs(self):
        cfg = eng.team(); cfg["members"]["ben"]["waits_ok"] = True
        eng.config("lead", json.dumps(cfg))
        a = self.add(only=["ada"]); b = self.add(only=["ben"])
        self.gets("ada", a); self.gets("ben", b)
        # 4 rounds busy, 16 rounds idle (or shell) -> 16/20 not busy
        for i in range(4):
            self.set("ada", "busy", 0, wrote=self.now)
            self.set("ben", "busy", 0, wrote=self.now)
            self.round(60)
        for i in range(16):
            self.set("ada", "shell", 0)
            self.set("ben", "shell", 0)
            self.round(60)
        with eng.data() as db:
            batch = loop.value(db, "batch") or []
        self.assertTrue(any(b["member"] == "ada" and "mostly waits" in b["text"] and f"task {a}" in b["text"] for b in batch), batch)
        self.assertFalse(any(b["member"] == "ben" and "mostly waits" in b["text"] for b in batch), batch)
        self.assertIn("WAITS ok:", self.log())

    def test_mostly_waits_combines_with_member_queue_as_one_reason(self):
        lock_file = os.path.join(self.dir, "shared.lock")
        cfg = eng.team(); cfg["queues"] = [os.path.join(self.dir, "*.lock")]
        eng.config("lead", json.dumps(cfg))
        a = self.add(only=["ada"]); self.gets("ada", a)
        pane = cfg["members"]["ada"]["pane"]
        seat = lambda pid: (pane, 1) if pid == 99999 else (None, 0)
        with mock.patch("window.seats", return_value=seat), \
             mock.patch("loop.find_queues", return_value=[dict(lock=lock_file, pids=[99999], longest=400)]), \
             mock.patch("os.getloadavg", return_value=(1.0, 1.0, 1.0)), \
             mock.patch("os.cpu_count", return_value=8):
            for _ in range(20):
                self.set("ada", "shell", 0)
                self.round(60)
        with eng.data() as db:
            batch = loop.value(db, "batch") or []
        hits = [b for b in batch if "shared.lock" in b["text"] or "mostly waits" in b["text"]]
        self.assertEqual(len(hits), 1, hits)
        self.assertIn("mostly waits", hits[0]["text"])
        self.assertIn("shared.lock", hits[0]["text"])

    def test_short_turns_with_large_context_detected_from_transcript(self):
        tr = os.path.join(self.dir, "spin.jsonl")
        base = int(self.now) - 600
        lines = []
        for i in range(11):
            t0 = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(base + i * 40))
            t1 = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(base + i * 40 + 10))
            lines.append(json.dumps({"type": "user", "timestamp": t0, "message": {"content": f"check {i}"}}))
            lines.append(json.dumps({"type": "assistant", "timestamp": t1,
                                     "message": {"content": [], "usage": {"input_tokens": 120000}}}))
        with open(tr, "w") as f:
            f.write("\n".join(lines) + "\n")
        got = loop.last_step(tr)
        self.assertEqual(got["used"], 120000)
        self.assertGreater(got["short_turns"], 10)
        self.assertTrue(got["all_short"])

    def test_rounds_log_and_status_last(self):
        self.add(level="high")
        self.set("cleo", "idle", 120)
        self.round()
        self.round(400)                                                         # > 5 min later
        self.round(60)
        rlog = os.path.join(self.team, "rounds.log")
        self.assertTrue(os.path.exists(rlog))
        with open(rlog) as f:
            lines = f.read().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("free=1(cleo)", lines[-1])
        out = loop.last_rounds(5)
        self.assertEqual(len(out.splitlines()), 2, out)                         # only last 5 min (rounds 2 and 3)
        # CLI eng status --last 5
        r = subprocess.run([sys.executable, os.path.join(eng.os.path.dirname(eng.__file__), "eng.py"),
                            "status", "--last", "5", "--dir", self.team], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        # Keep cap at ROUNDS_KEEP
        with mock.patch("loop.ROUNDS_KEEP", 2):
            self.round(60)
        with open(rlog) as f:
            self.assertEqual(len(f.read().splitlines()), 2)

    def test_mostly_waiting_member_gets_fitting_side_task_without_machine_conflict(self):
        a = self.add(only=["ada"], machines=["bench"]); self.gets("ada", a)
        # Side task needing the same machine is blocked; side task without conflict fits
        s_conflict = self.add("needs bench", side=True, machines=["bench"])
        s_ok = self.add("watch logs", side=True)
        for _ in range(19):
            self.set("ada", "idle", 10)
            self.round(60)
        self.set("ada", "idle", 10)
        got = self.round(60)
        acts = [n for n in got if n[0] == "ACT" and n[1] == "ada"]
        self.assertTrue(any(n[2] == s_ok and "Run: eng next" in n[3] for n in acts), acts)
        self.assertFalse(any(n[2] == s_conflict for n in acts), acts)

    def test_bug4a_live_old_remind_does_not_shadow_side_task_offer(self):
        # Live mode Claude Code: ada is idle >= REMIND with a running task; old remind must not hide side offer.
        a = self.add(only=["ada"]); self.gets("ada", a)
        s_ok = self.add("watch logs", side=True)
        typed_lines = []
        def fake_type(cfg, pane, text, before_enter=None):
            if before_enter:
                before_enter()
            typed_lines.append((pane, text))
            return None
        with mock.patch("window.server", return_value=[1234, 1]), \
             mock.patch("window.type_line", side_effect=fake_type):
            for w in eng.team()["members"]:
                self.set(w, "busy", 0, wrote=self.now)
            loop.mode("lead", "live")
            # Stay idle in the same session so remind is emitted and typed on round 1, then stays in acts_found
            self.set("ada", "idle", loop.REMIND + 10, session="sess-ada")
            for _ in range(20):
                self.round(60)
        # First typed line is remind, second must be the side task offer
        self.assertGreaterEqual(len(typed_lines), 2, f"side task shadowed by remind: {typed_lines}")
        with eng.data() as db:
            side_n = db.execute("SELECT typed FROM notice WHERE key LIKE 'side ada %'").fetchone()
        self.assertIsNotNone(side_n, "no side notice created")
        self.assertIsNotNone(side_n["typed"], "side notice was never typed in live mode")

    def test_bug4b_live_send_member_in_shell_gets_side_task_offered(self):
        # Live mode external state+send member (agy) in shell state gets side task sent.
        hit = os.path.join(self.dir, "side_hit")
        snd = os.path.join(self.dir, "snd.sh")
        with open(snd, "w") as f:
            f.write(f"#!/bin/sh\ncat >> {hit}\necho started\n")
        os.chmod(snd, 0o755)
        cfg = eng.team()
        cfg["members"]["ada"].pop("pane", None)
        cfg["members"]["ada"]["state"] = [sys.executable, "-c", "print('shell 0 90.0')"]
        cfg["members"]["ada"]["send"] = [snd]
        eng.config("lead", json.dumps(cfg))
        a = self.add(only=["ada"]); self.gets("ada", a)
        s_ok = self.add("watch logs", side=True)
        for w, m in eng.team()["members"].items():
            if m.get("pane"):
                self.set(w, "busy", 0, wrote=self.now)
        with mock.patch("loop.look", side_effect=lambda m, seat: dict(state="shell", since=None, used=0, quota=90.0)
                        if m.get("state") else self.states.get(m.get("pane"))):
            loop.mode("lead", "live")
            for _ in range(20):
                self.round(60)
        self.assertTrue(os.path.exists(hit), "send was never invoked for side task on shell member")
        with open(hit) as f:
            sent = f.read()
        self.assertIn("next", sent)
        self.assertIn("--from ada", sent)

    def test_bug5_multi_tool_turns_over_30s_are_not_short_and_of_jams_reports_real_spin(self):
        # 11 normal 45-second turns (tool call at +5s, tool_result at +6s, final reply at +45s) -> NOT spinning.
        tr_ok = os.path.join(self.dir, "multi_tool.jsonl")
        base = int(self.now) - 600
        lines = []
        for i in range(11):
            t0 = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(base + i * 50))
            t1 = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(base + i * 50 + 5))
            t2 = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(base + i * 50 + 6))
            t3 = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(base + i * 50 + 45))
            lines.append(json.dumps({"type": "user", "timestamp": t0, "message": {"content": f"task {i}"}}))
            lines.append(json.dumps({"type": "assistant", "timestamp": t1,
                                     "message": {"content": [{"type": "tool_use"}], "usage": {"input_tokens": 120000}}}))
            lines.append(json.dumps({"type": "user", "timestamp": t2,
                                     "message": {"content": [{"type": "tool_result", "content": "ok"}]}}))
            lines.append(json.dumps({"type": "assistant", "timestamp": t3,
                                     "message": {"content": [{"type": "text", "text": "done"}], "usage": {"input_tokens": 125000}}}))
        with open(tr_ok, "w") as f:
            f.write("\n".join(lines) + "\n")
        got = loop.last_step(tr_ok)
        self.assertEqual(got["short_turns"], 0, got)
        self.assertFalse(got["all_short"], got)

        # End-to-end of_jams() spin detection when a member really has >10 short turns with large context
        self.set("ada", "idle", 10, used=150000, short_turns=11, all_short=True)
        self.round(60)
        with eng.data() as db:
            batch = loop.value(db, "batch") or []
        self.assertTrue(any(b["member"] == "ada" and "short turns" in b["text"] for b in batch), batch)

    def test_small4_per_key_dedup_and_waits_ok_does_not_suppress_queue(self):
        self.now = (int(self.now) // 3600) * 3600 + 60                          # stay inside one hour bucket
        lock1 = os.path.join(self.dir, "q1.lock")
        lock2 = os.path.join(self.dir, "q2.lock")
        cfg = eng.team()
        cfg["members"]["ada"]["waits_ok"] = True
        cfg["members"]["ben"]["waits_ok"] = True
        cfg["queues"] = [os.path.join(self.dir, "*.lock")]
        eng.config("lead", json.dumps(cfg))
        a = self.add(only=["ada"]); b = self.add(only=["ben"])
        self.gets("ada", a); self.gets("ben", b)
        pane_ada = cfg["members"]["ada"]["pane"]
        seat = lambda pid: (pane_ada, 1) if pid == 99991 else (None, 0)
        # 1. Two waits_ok members should each log WAITS ok only ONCE across multiple rounds
        with mock.patch("window.seats", return_value=seat), \
             mock.patch("loop.find_queues", return_value=[dict(lock=lock1, pids=[99991], longest=400)]), \
             mock.patch("os.getloadavg", return_value=(1.0, 1.0, 1.0)), \
             mock.patch("os.cpu_count", return_value=8):
            for _ in range(22):
                self.set("ada", "shell", 0)
                self.set("ben", "shell", 0)
                self.round(60)
        lg = self.log()
        self.assertEqual(lg.count("WAITS ok: ada"), 1, lg)
        self.assertEqual(lg.count("WAITS ok: ben"), 1, lg)
        # And waits_ok ada standing in lock1 must NOT suppress the low-load queue alert for lock1
        with eng.data() as db:
            batch = loop.value(db, "batch") or []
        self.assertTrue(any("q1.lock" in item["text"] and "second lane" in item["text"] for item in batch), batch)

        # 2. Two high-load queues should each log QUEUE ok only ONCE across multiple rounds
        with mock.patch("loop.find_queues", return_value=[
                dict(lock=lock1, pids=[1], longest=400),
                dict(lock=lock2, pids=[2], longest=400)]), \
             mock.patch("os.getloadavg", return_value=(6.0, 6.0, 6.0)), \
             mock.patch("os.cpu_count", return_value=8):
            self.round(60)
            self.round(60)
        lg = self.log()
        self.assertEqual(lg.count("QUEUE ok: queue at q1.lock"), 1, lg)
        self.assertEqual(lg.count("QUEUE ok: queue at q2.lock"), 1, lg)

    def test_small5_rounds_log_typed_only_records_actually_typed_acts(self):
        a = self.add(only=["ada"])
        self.set("ada", "idle", loop.REMIND + 10, session="s1")
        # In dry mode, nothing is typed -> rounds.log must say typed=none
        self.round()
        rlog = os.path.join(self.team, "rounds.log")
        with open(rlog) as f:
            dry_line = f.read().splitlines()[-1]
        self.assertIn("typed=none", dry_line)
        # In live mode, round 1 types next -> typed=ada:next; round 2 skips already-typed -> typed=none
        for w in eng.team()["members"]:
            if w != "ada":
                self.set(w, "busy", 0, wrote=self.now)
        with mock.patch("window.server", return_value=[1234, 1]), \
             mock.patch("window.type_line", side_effect=lambda cfg, pane, text, before_enter=None: before_enter() and None):
            loop.mode("lead", "live")
            self.round(60)
            self.round(60)
        with open(rlog) as f:
            lines = f.read().splitlines()
        self.assertIn("typed=ada:next", lines[-2])
        self.assertIn("typed=none", lines[-1])

    def test_look_that_goes_back_to_its_reviewer_is_typed_again_once(self):
        a = self.add(needs_look=True, only=["ada"], look_by=["ben"])
        look, typed = a + 1, []

        def fake_type(cfg, pane, text, before_enter=None):
            before_enter()
            typed.append(pane)
        for w in eng.team()["members"]:
            self.set(w, "busy", 0, wrote=self.now)
        with mock.patch("window.server", return_value=[1234, 1]), \
             mock.patch("window.type_line", side_effect=fake_type):
            loop.mode("lead", "live")
            self.gets("ada", a)
            self.done("ada", a)
            self.set("ben", "idle", loop.REMIND + 10, session="b")
            self.round(60)
            self.assertEqual(len(typed), 1, typed)
            self.gets("ben", look)
            self.set("ben", "busy", 0, wrote=self.now, session="b")
            self.round(60)
            self.done("ben", look, "RED", "fix bug")
            self.gets("ada", a)
            self.done("ada", a)                         # the same look goes to ben again, in the same session
            self.set("ben", "idle", loop.REMIND + 10, session="b")
            for _ in range(4):
                self.round(60)
        self.assertEqual(len(typed), 2, self.log())
        self.assertNotIn("not typed again", self.log())

    def test_returned_task_after_red_look_is_typed_and_sent_again(self):
        # 1. Claude Code (live mode): task typed to ada -> ada DONE -> ben RED look -> returned to ada -> typed again
        a = self.add(needs_look=True, only=["ada"], look_by=["ben"])
        typed_lines = []
        def fake_type(cfg, pane, text, before_enter=None):
            if before_enter:
                before_enter()
            typed_lines.append((pane, text))
            return None
        for w in eng.team()["members"]:
            self.set(w, "busy", 0, wrote=self.now)
        with mock.patch("window.server", return_value=[1234, 1]), \
             mock.patch("window.type_line", side_effect=fake_type):
            loop.mode("lead", "live")
            self.set("ada", "idle", loop.REMIND + 10, session="sess-1")
            self.round(60)
            self.assertEqual(len(typed_lines), 1, typed_lines)
            self.gets("ada", a)
            self.set("ada", "busy", 0, wrote=self.now, session="sess-1")
            self.round(60)
            self.done("ada", a)
            look = a + 1
            self.gets("ben", look)
            self.done("ben", look, "RED", "fix bug")
            # Now task a is back to ada (READY); ada is idle in a new idle episode of the SAME session
            self.set("ada", "idle", loop.REMIND + 10, session="sess-1")
            self.round(60)
        self.assertEqual(len(typed_lines), 2, f"returned task was not typed again: {typed_lines}")
        self.assertNotIn("not typed again", self.log())

        # 2. External state+send member (live mode): same return after RED look must be sent again
        hit = os.path.join(self.dir, "return_hit")
        snd = os.path.join(self.dir, "ret_snd.sh")
        with open(snd, "w") as f:
            f.write(f"#!/bin/sh\ncat >> {hit}\necho started\n")
        os.chmod(snd, 0o755)
        cfg = eng.team()
        cfg["members"]["dora"].pop("pane", None)
        cfg["members"]["dora"]["state"] = [sys.executable, "-c", "print('idle 0 90.0')"]
        cfg["members"]["dora"]["send"] = [snd]
        eng.config("lead", json.dumps(cfg))
        b = self.add(needs_look=True, only=["dora"], look_by=["ben"])
        dora_state = ["idle"]
        with mock.patch("loop.look", side_effect=lambda m, seat: dict(state=dora_state[0], since=None, used=0, quota=90.0)
                        if m.get("state") else self.states.get(m.get("pane"))):
            self.round(60)
            self.round(loop.REMIND + 10)
            self.assertTrue(os.path.exists(hit))
            with open(hit) as f:
                first_count = len(f.read().splitlines())
            self.assertEqual(first_count, 1)
            self.gets("dora", b)
            dora_state[0] = "busy"
            self.round(60)
            self.done("dora", b)
            look2 = b + 1
            self.gets("ben", look2)
            self.done("ben", look2, "RED", "fix again")
            dora_state[0] = "idle"
            self.round(60)
            self.round(loop.REMIND + 10)
        with open(hit) as f:
            second_count = len(f.read().splitlines())
        self.assertEqual(second_count, 2, "returned task was not sent again to send member")


if __name__ == "__main__":
    unittest.main()
