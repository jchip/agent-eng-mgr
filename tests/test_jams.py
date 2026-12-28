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


if __name__ == "__main__":
    unittest.main()
