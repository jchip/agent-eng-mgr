"""The loop. Most tests give it the members' states. Sources reads them from files of the real shape, but not from a real session."""
import json, os, re, signal, subprocess, sys, time, unittest
from unittest import mock

from test_eng import ROOT, Case, eng
import loop
REAL_LOOK = loop.look

MIN = 60


class Loop(Case):
    def setUp(self):
        super().setUp()
        self.now, self.states, self.jumped = time.time(), {}, 0
        for what, new in ((("loop.look",), lambda m, seat: self.states.get(m["pane"])), (("time.time",), lambda: self.now), (("time.monotonic",), lambda: self.now - self.jumped)):
            p = mock.patch(*what, new); p.start(); self.addCleanup(p.stop)

    def set(self, who, state="idle", ago=0, **more):
        """The member is in this state since so many seconds."""
        self.states[eng.team()["members"][who]["pane"]] = dict(state=state, since=self.now - ago, used=more.pop("used", 0), **more)

    def round(self, later=0):
        """One round, so many seconds later. Its new notices, without the task's and the member's details."""
        self.now += later
        with eng.data() as db:
            last = eng.col(db, "SELECT coalesce(max(id), 0) FROM notice")[0]
        loop.one_round()
        with eng.data() as db:
            return [(n["mark"], n["member"], n["task"], (f"Run: eng {n['types']}: " if n["types"] else "") + n["text"]) for n in db.execute("SELECT * FROM notice WHERE id > ? ORDER BY id", (last,))]

    def one(self, got, mark, who, task, text):
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0][:3], (mark, who, task)); self.assertIn(text, got[0][3])

    def log(self):
        with open(os.path.join(self.team, "loop.log")) as f:
            return f.read()


class Rules(Loop):
    def test_idle_with_a_task(self):
        a = self.add(); self.gets("ada", a); self.set("ada", ago=3600)          # idle for an hour, but the task is new
        self.assertEqual(self.round(110), [])
        self.one(self.round(20), "ACT", "ada", a, "Run: eng next")
        self.assertEqual(self.round(60), [])                                    # once
        self.one(self.round(120), "NOW", None, None, f"ada task {a}: idle for 5 min with a task")
        self.one(self.round(3600), "NOW", None, None, f"ada task {a}: nobody is working")
        self.assertEqual(self.round(3600), [])
        self.set("ada", ago=130); self.one(self.round(), "ACT", "ada", a, "Run: eng next")      # idle again, so again
        self.assertIn(f"WOULD type to ada task {a}: \"{loop.line('next', 'ada')}\": idle for", self.log())

    def test_busy_is_left_alone(self):
        a = self.add(); self.gets("ada", a)
        self.set("ada", "busy", 9999, wrote=self.now, used=900000, cache_ends=self.now + 60); self.assertEqual(self.round(), [])

    def test_a_running_command_of_its_own(self):
        a = self.add(); self.gets("ada", a); self.set("ada", "shell", 9999, used=900000, cache_ends=self.now + 60)
        got = self.round(); self.one(got, "ACT", "ada", a, "Run: eng compact")
        self.assertIn('WOULD type to ada task 1: "/compact"', self.log())
        self.now += 1600; self.set("ada", "shell", 9999)
        self.one(self.round(), "NOW", None, None, f"decide: ada task {a}: has waited 27 min")
        self.assertEqual(self.round(loop.LATER), [])

    def test_a_leftover_shell_hides_no_ready_task(self):
        self.set("ada", "shell", 100); self.assertEqual(self.round(100), [])            # nothing is READY, under FREE_WAIT
        a = self.add(); self.set("ada", "shell", 290); self.assertEqual(self.round(), [])
        self.one(self.round(20), "ACT", "ada", a, "Run: eng next")
        self.assertIn(f"WOULD type to ada task {a}: \"{loop.line('next', 'ada')}\"", self.log())
        self.assertEqual(self.round(300), [])                                           # once
        # /clear and save are still never typed while a shell runs
        self.set("ada", "shell", 400, used=900000, cache_ends=self.now + 60)
        got = self.round()
        self.assertTrue(any("AEM types no save: a command of its own still runs" in n[3] for n in got), got)
        # a task in WAITS from its own QUESTION no longer blocks the next line, also in shell
        self.gets("ben", a); eng.report("ben", a, "QUESTION", "?"); b = self.add(only=["ben"])
        self.set("ben", "shell", 400)
        got = self.round()
        self.one([n for n in got if n[0] == "ACT"], "ACT", "ben", b, "Run: eng next")

    def test_nothing_is_typed_to_a_member_that_waits(self):
        cfg = eng.team(); cfg["members"]["ada"]["context"] = 150_000; eng.config("lead", json.dumps(cfg))
        a = self.add(); self.gets("ada", a); eng.report("ada", a, "QUESTION", "red or blue?")
        self.set("ada", session="sample", user_prompt=True, used=900000, cache_ends=self.now + 12 * 60)
        self.assertFalse(any(n[0] == "ACT" for n in self.round(9 * 60 - 1)))
        b = self.add(only=["ada"])
        self.one([n for n in self.round(1) if n[0] == "ACT"], "ACT", "ada", b, "Run: eng next")
        self.assertEqual((self.task(a)["state"], self.task(b)["state"]), ("WAITS", "READY"))
        self.assertIn(f'WOULD type to ada task {b}: "{loop.line("next", "ada")}"', self.log())
        self.assertNotIn("eng.py save", self.log())

    def test_red_look_does_not_block_loop_typing_to_reviewer(self):
        a = self.add(needs_look=True, only=["ada"], look_by=["ben"])
        self.gets("ada", a); self.done("ada", a); look = a + 1
        self.gets("ben", look); self.done("ben", look, "RED", "needs fix")
        c = self.add(only=["ben"]); self.set("ben", "idle", 130)
        got = self.round()
        self.assertIn(("ACT", "ben", c), [n[:3] for n in got], got)

    def test_hold_requests_only_stop_until_acknowledged(self):
        a = self.add(); self.gets("ada", a); self.edit(a, hold="wait for lead"); self.add(); self.set("ada", ago=400)
        self.one(self.round(), "ACT", "ada", a, "Run: eng stop")
        self.assertEqual(self.round(loop.LATER), [])
        self.assertNotIn("eng.py next", self.log())

    def test_nothing_is_typed_to_a_member_with_a_done_report(self):
        b = self.add(only=["ben"]); self.assertIn(f"YOUR TASK\nTask {b} ", eng.next_task("ben", b))
        with eng.data() as db: eng.store(db, b, "DONE", "ben", "all done", self.file)
        self.set("ben", ago=400); self.assertEqual(self.round(400), [])
        got = self.round(loop.LATER)
        self.assertIn(f"task {b} already has a DONE report", str(got))
        self.assertNotIn("and no report", str(got)); self.assertNotIn("WOULD", self.log())
        self.edit(b, state="WAITS"); self.edit(b, state="READY"); self.gets("ben", b); self.set("ben", ago=400)
        got = self.round(400); self.assertIn("ACT", [n[0] for n in got if n[1] == "ben"])

    def test_one_odd_member_hides_nobody(self):
        self.add(); real = loop.claude
        with mock.patch("loop.claude", side_effect=KeyError("sessionId")): self.assertEqual(REAL_LOOK({"pane": "%7"}, None)["state"], "unreadable")
        self.set("ben", "unreadable"); self.set("ada", ago=130); self.assertIn("ACT", [n[0] for n in self.round() if n[1] == "ada"])

    def test_idle_without_a_task(self):
        a = self.add(); self.set("ada", "busy"); self.assertEqual(self.round(), [])
        self.set("ada")
        self.one(self.round(), "ACT", "ada", a, "this task fits")
        self.assertEqual(self.task(a)["state"], "READY")                        # dry: nothing is given
        self.assertEqual(self.round(600), [])
        self.edit(a, state="DROPPED"); b = self.add()
        self.one(self.round(), "ACT", "ada", b, "this task fits")

    def test_a_side_task_allows_higher_priority_wake(self):
        a = self.add(side=True, priority=2); self.gets("ada", a); b = self.add(priority=1); self.set("ada", ago=300)
        self.one(self.round(130), "ACT", "ada", b, "this task fits")

    def test_nothing_fits(self):
        self.add(level="high"); self.now += loop.LEAD_QUIET + 10; self.set("cleo", ago=loop.FREE_WAIT)
        self.one(self.round(), "NOW", None, None, "cleo free 5 min (level")
        self.assertEqual(self.round(300), [])

    def test_a_dialog_or_no_session(self):
        for state in ("waiting", "gone", "unreadable"):
            self.set("ada", state, 110); self.assertEqual(self.round(), [])
            self.one(self.round(20), "NOW", None, None, state); self.assertEqual(self.round(600), [])

    def test_stuck(self):
        a = self.add(); self.gets("ada", a)
        self.set("ada", "shell", 9999, wrote=self.now - 9999); self.assertEqual(self.round(), [])
        self.set("ada", "busy", 9999, wrote=self.now - 1490); self.assertEqual(self.round(), [])
        self.one(self.round(20), "NOW", None, None, "nothing written for 25 min"); self.assertEqual(self.round(60), [])

    def test_no_alarm_after_a_sleep(self):
        self.set("ada", "busy", 60, wrote=self.now); self.assertEqual(self.round(), [])
        self.assertEqual(self.round(7200), []); self.assertEqual(self.round(60), [])        # it slept for two hours too
        for _ in range(24): self.assertEqual(self.round(59), [])
        self.one(self.round(59), "NOW", None, None, "nothing written for 26 min")

    def test_reports(self):
        a = self.add(kind="code", priority=1); self.gets("ada", a)
        self.done("ada", a, "GREEN"); self.assertEqual(self.round(), [])                    # GREEN is collected
        self.done("ada", a, "QUESTION")
        got = self.round(); self.one(got, "NOW", None, None, f"QUESTION: it is so ({self.file})")
        self.assertIn(f"GREEN: it is so ({self.file})", got[0][3])
        self.done("ada", a, "RED")
        self.one(self.round(), "NOW", None, None, f"RED: it is so ({self.file})")           # P1 RED interrupts
        self.done("ada", a, "DONE"); self.assertEqual(self.round(), [])                     # DONE is collected
        self.one(self.round(loop.LATER), "NOW", None, None, f"DONE: it is so ({self.file})")
        b = self.add(); self.gets("ada", b); eng.report("ada", b, "QUESTION", "?"); self.round(); eng.answer("lead", b, "yes")
        self.assertEqual(self.round(), [])

    def test_time_is_over(self):
        a = self.add(minutes=10); self.gets("ada", a)
        self.set("ada", "busy")
        self.assertEqual(self.round(590), []); self.assertEqual(self.round(20), [])         # collected
        self.one(self.round(loop.LATER), "NOW", None, None, "its time ended"); self.assertEqual(self.round(600), [])

    def test_a_machine_held_too_long(self):
        a = self.add(machines=["bench"], minutes=10); self.gets("ada", a); self.done("ada", a, "RED"); self.round()
        self.assertEqual(self.round(500), [])
        self.assertEqual(self.round(110), [])                                               # collected
        b = self.add(machines=["bench"])
        self.one(self.round(), "NOW", None, None, f"Task {b} waits for it"); self.assertEqual(self.round(600), [])
        eng.free("ada", "bench"); self.assertEqual(self.round(), [])

    def test_a_machine_without_an_end_time(self):
        self.set("ada", "busy")
        a = self.add(machines=["bench"]); self.gets("ada", a); self.assertEqual(self.round(9999), [])
        eng.report("ada", a, "QUESTION", "A or B?")
        self.assertIn("WAITS and still holds bench, with no end time", self.round()[0][3])

    def test_clear(self):
        hold = lambda **k: self.set("ada", "idle", 60, **k)
        hold(used=100_000, cache_ends=self.now + 610); self.assertEqual(self.round(), [])
        self.one(self.round(20), "ACT", "ada", None, "Run: eng save: its cache ends in 10 min with 100k"); self.assertEqual(self.round(5), [])
        hold(used=49_000, cache_ends=self.now + 100); self.assertEqual(self.round(), [])            # under default 50k limit
        hold(used=200_000, cache_ends=self.now - 1)
        self.one(self.round(), "NOW", None, None, "Cache expired (observed)")
        cfg = eng.team(); cfg["members"]["ada"]["context"] = 150_000; eng.config("lead", json.dumps(cfg)); a = self.add()
        self.assertEqual(self.round(70), [])  # A new task cannot trigger a save after expiry.
        hold(used=200_000, cache_ends=self.now + 3600)
        self.one(self.round(70), "ACT", "ada", a, f"Run: eng save: idle with 200k context, task {a} is new work")
        self.gets("ada", a)
        hold(used=200_000, cache_ends=self.now + 3600)
        self.one(self.round(70), "ACT", "ada", None, "Run: eng save: idle with 200k context, its limit is 150k")

    def test_a_machine_of_another_team(self):
        self.new_team("a", machines_db="../s.db"); a = self.add(machines=["bench"], minutes=10); self.gets("ada", a)
        self.new_team("b", machines_db="../s.db"); self.add(hold="x")                  # it has the same number
        self.assertEqual(self.round(700), [])

    def test_quota(self):
        self.set("ada", "busy", quota=5.0); self.assertEqual(self.round(), [])
        self.set("ada", "busy", quota=4.0); self.assertEqual(self.round(), [])
        self.one(self.round(loop.LATER), "NOW", None, None, "4 % of its quota"); self.assertEqual(self.round(1), [])

    def test_since_is_kept_when_the_source_doesnt_know_it(self):
        self.states["%1"] = dict(state="waiting", since=None, used=0); self.assertEqual(self.round(), [])
        self.states["%1"] = dict(state="waiting", since=None, used=0); self.one(self.round(130), "NOW", None, None, "waiting for 2 min")
        self.states["%1"] = dict(state="gone", since=None, used=0); self.assertEqual(self.round(), [])

    def test_out(self):
        cfg = eng.team(); cfg["members"]["ada"]["out"] = "no quota"; eng.config("lead", json.dumps(cfg))
        self.set("ada", "waiting", 999); self.assertEqual(self.round(), [])

    def test_off(self):
        self.no("only lead", loop.mode, "ada", "off")
        self.set("ada", "waiting", 999); loop.mode("lead", "off"); self.assertEqual(self.round(), [])
        self.assertEqual(eng.status()["loop"]["beat"], self.now)                        # off is not dead
        self.assertIn("mode off", eng.screen(eng.status())); loop.mode("lead", "dry"); self.assertEqual(len(self.round()), 1)


class Wait(Loop):
    def setUp(self):
        super().setUp()
        real = time.sleep
        def sleep(s):
            if s < 1: return real(s)                    # not eng: subprocess waits for its program
            self.now += s; self.slept += s; self.beats and self.beat()
        self.slept, self.beats = 0, True
        p = mock.patch("time.sleep", sleep); p.start(); self.addCleanup(p.stop); self.beat()

    def beat(self):
        with eng.data() as db: loop.value(db, "beat", self.now)

    def waits(self, *a, **k):
        """The lead waits, and has seen all."""
        new = loop.wait(*a, **k); loop.told(new)
        return new

    def test_only_what_was_shown_is_told(self):
        loop.mode("lead", "off")
        for n in range(20):
            a = self.add(); self.gets("ada", a); self.done("ada", a, "RED", f"fault number {n}")
        seen = []
        for more in (12, 4, 0):
            text, shown = loop.short(loop.wait("lead")); loop.told(shown); seen += re.findall(r"fault number (\d+)", text)
            self.assertEqual(len(re.findall("and (\\d+) more", text)), bool(more)); self.assertLessEqual(text.count("\n"), 9)
            if more: self.assertIn(f"and {more} more", text)
        self.assertEqual(seen, [str(n) for n in range(20)])

    def test_what_nobody_saw_comes_again(self):
        a = self.add(priority=1); self.gets("ada", a); self.done("ada", a, "RED"); self.round()
        self.assertEqual(len(loop.wait("lead")), 1); self.assertEqual(len(self.waits("lead")), 1); self.assertEqual(self.slept, 0)

    def test_now_brings_the_rest_along_and_each_once(self):
        a = self.add(priority=1); self.gets("ada", a); self.done("ada", a, "GREEN"); self.round(); self.done("ada", a, "RED"); self.round()
        got = self.waits("lead"); self.assertEqual([n["mark"] for n in got], ["NOW"]); self.assertEqual(self.slept, 0)
        self.assertIn("RED:", got[0]["text"]); self.assertIn("GREEN:", got[0]["text"])
        self.assertIn("nothing in 1 hours", self.waits("lead", hours=1)[0]["text"])

    def test_a_question_from_before_needs_no_loop(self):
        self.beats = False
        with eng.data() as db: loop.discard(db, "beat")
        a = self.add(); self.gets("ada", a); eng.report("ada", a, "QUESTION", "A or B?")
        new = self.waits("lead"); self.assertEqual((self.slept, len(new), new[0]["mark"], new[0]["task"]), (0, 1, "NOW", a))
        self.assertIn("A or B?", new[0]["text"])
        with open(os.path.join(self.team, "loop.log")) as f: self.assertIn("A or B?", f.read())
        self.assertEqual(self.round(), []); self.beats = True; self.beat()                    # and only once, also with the loop
        self.assertIn("nothing in", self.waits("lead", hours=1)[0]["text"])

    def test_what_came_before_comes_at_once_the_rest_after_half_an_hour(self):
        loop.mode("lead", "off")
        a = self.add(); self.gets("ada", a); self.done("ada", a, "GREEN", "part one")
        self.assertIn("part one", self.waits("lead")[0]["text"]); self.assertEqual(self.slept, 0)
        beat, sent = self.beat, []
        def later(): beat(); sent or (sent.append(1), self.done("ada", a, "GREEN", "part two"))
        self.beat = later; new = self.waits("lead")
        self.assertEqual([n["text"] for n in new], [f"GREEN: part two ({self.file})"]); self.assertAlmostEqual(self.slept, 1800, delta=10)

    def test_the_end_of_the_wait(self):
        self.assertIn("nothing in 1 hours", self.waits("lead", hours=1)[0]["text"]); self.assertAlmostEqual(self.slept, 3600, delta=10)

    def test_a_dry_loop_tells_the_lead_what_it_would_type(self):
        self.add(); self.set("ada", ago=130); self.one(self.round(), "ACT", "ada", 1, "fits")
        text = loop.short(self.waits("lead"))[0]; self.assertEqual(self.slept, 0); self.assertRegex(text, '^WOULD type to ada task 1: "Run: python3 .* next --dir .* --from ada"')
        self.assertIn("nothing in", self.waits("lead", hours=1)[0]["text"])

    def test_a_dead_loop(self):
        self.beats = False
        self.assertIn("the loop doesn't run", self.waits("lead")[0]["text"]); self.assertTrue(30 <= self.slept <= 190)
        self.now += 9999; self.slept = 0; self.waits("lead"); self.assertGreaterEqual(self.slept, 30)     # it may just be starting

    def test_the_computer_slept_or_the_clock_was_set(self):
        for jump in (7200, -3600):
            n, beat = [], self.beat
            def beats():
                n.append(1)
                if len(n) == 3: self.now += jump; self.jumped += jump           # the loop's next round comes a minute later
                if len(n) % 12 == 0: beat()
            self.beat = beats; self.assertIn("nothing in 1 hours", self.waits("lead", hours=1)[0]["text"]); self.beat = beat; beat()
        self.beats = False; self.slept = 0; self.now -= 3600; self.jumped -= 3600
        self.assertIn("the loop doesn't run", self.waits("lead")[0]["text"]); self.assertLessEqual(self.slept, 200)
        self.assertIn("no round of the loop for 57 min", eng.screen(eng.status()))

    def test_only_the_lead(self): self.no("only lead", loop.wait, "ada")

    def test_ten_lines(self):
        for n in (1, 9, 10, 40):
            text = loop.short([loop.notice("NOW", "", "ada", i, "x" * 700 + "?", "lead") for i in range(n)])[0].split("\n")
            self.assertLessEqual(len(text), 10); self.assertIn("loop.log", text[-1]); self.assertIn("x" * 700 + "?", text[0])
        self.assertIn("and 32 more", text[-2])

    def test_status_and_next_say_that_the_loop_is_dead(self):
        says = "no round of the loop for 60 min"
        self.now += 3600; self.assertIn(says, eng.screen(eng.status())); self.assertIn(says, eng.next_task("ada"))
        loop.mode("lead", "off"); self.assertNotIn("no round", eng.screen(eng.status())); self.assertNotIn("no round", eng.next_task("ada"))
        loop.mode("lead", "dry"); self.beat(); self.assertNotIn("no round", eng.screen(eng.status()))
        self.new_team("fresh"); self.assertNotIn("no round", eng.next_task("ada"))                     # it never had a loop


class Sources(Case):
    def seat(self, pid): return self.at.get(pid, (None, 0))

    def session(self, pid, pane="%7", **more):
        for d in ("sessions", "projects/x"): os.makedirs(os.path.join(self.dir, ".claude", d), exist_ok=True)
        with open(os.path.join(self.dir, ".claude/sessions", f"{pid}.json"), "w") as f:
            self.at[pid] = (pane, 1); json.dump({"pid": pid, "sessionId": f"s{pid}", "status": "idle", "statusUpdatedAt": 5000, **more}, f)

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, HOME=self.dir); p.start(); self.addCleanup(p.stop); self.at = {}

    def test_claude(self):
        gone = subprocess.Popen(["true"]); gone.wait()
        self.session(gone.pid, statusUpdatedAt=9000); del self.at[gone.pid]; self.assertEqual(loop.claude("%7", self.seat)["state"], "gone")
        self.session(os.getpid()); self.session(os.getppid(), pane="%17", status="busy", statusUpdatedAt=9000)
        self.assertEqual({k: loop.claude("%7", self.seat)[k] for k in ("state", "since", "used")}, dict(state="idle", since=5, used=0))
        step = lambda used, **k: json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:00:00.000Z", "message": {"usage": {"input_tokens": 1, "cache_read_input_tokens": used, "cache_creation": {}}}, **k})
        with open(os.path.join(self.dir, f".claude/projects/x/s{os.getpid()}.jsonl"), "w") as f:
            f.write("\n".join([step(5), step(1000), step(7, isSidechain=True), '{"usage": 3}', '{"usage"', ""]))
        got = loop.claude("%7", self.seat); self.assertEqual((got["used"], got["cache_ends"]), (1001, 1767225600 + 3600)); self.assertAlmostEqual(got["wrote"], time.time(), delta=60)

    def test_queued_command_counts_as_asked(self):
        tr = os.path.join(self.dir, "tr.jsonl")
        with open(tr, "w") as f:
            f.write(json.dumps({"type": "user", "timestamp": "2026-01-01T00:00:00.000Z", "message": {"content": "hi"}}) + "\n")
            f.write(json.dumps({"type": "attachment", "timestamp": "2026-01-01T00:05:00.000Z", "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": "do X"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:06:00.000Z", "message": {"content": [], "usage": {"input_tokens": 42}}}) + "\n")
        got = loop.last_step(tr)
        self.assertEqual(got["used"], 42)
        self.assertEqual(got["asked"], 1767225600 + 300)

    def test_last_step_keeps_usage_when_new_ask_is_at_tail(self):
        tr = os.path.join(self.dir, "tr.jsonl")
        with open(tr, "w") as f:
            f.write(json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:01:00.000Z", "message": {"content": [], "usage": {"input_tokens": 125000}}}) + "\n")
            f.write(json.dumps({"type": "user", "timestamp": "2026-01-01T00:02:00.000Z", "message": {"content": "first"}}) + "\n")
            f.write(json.dumps({"type": "user", "timestamp": "2026-01-01T00:03:00.000Z", "message": {"content": "second"}}) + "\n")
        got = loop.last_step(tr)
        self.assertEqual(got["used"], 125000)
        self.assertEqual(got["cache_ends"], 1767225600 + 60 + 3600)
        self.assertEqual(got["asked"], 1767225600 + 180)
        with open(tr, "w") as f:
            f.write(json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:01:00.000Z", "message": {"content": [], "usage": {"input_tokens": 90000}}}) + "\n")
            f.write(json.dumps({"type": "attachment", "timestamp": "2026-01-01T00:04:00.000Z", "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": "queued"}}) + "\n")
        got2 = loop.last_step(tr)
        self.assertEqual(got2["used"], 90000)
        self.assertEqual(got2["asked"], 1767225600 + 240)

    def test_an_odd_session_file_hides_nobody(self):
        self.session(os.getpid()); self.session(os.getppid(), pane="%8", statusUpdatedAt="x"); self.session(1, pane="%9")
        with open(os.path.join(self.dir, ".claude/sessions/2.json"), "w") as f: f.write("[1]")
        with open(os.path.join(self.dir, ".claude/sessions/3.json"), "w") as f: json.dump({"pid": 3, "status": "idle"}, f)
        self.at[3] = ("%10", 1)
        self.session(4, pane="%11", status=None, statusUpdatedAt=None)
        self.assertEqual(loop.claude("%7", self.seat)["state"], "idle")
        self.assertEqual(REAL_LOOK({"pane": "%8"}, self.seat)["state"], "unreadable")
        self.assertEqual(REAL_LOOK({"pane": "%10"}, self.seat)["state"], "gone")
        self.assertEqual(REAL_LOOK({"pane": "%11"}, self.seat)["state"], "unknown")
        self.assertEqual(REAL_LOOK({"state": [sys.executable, "-c", "print('idle 1e309 ?')"]}, None)["state"], "unreadable")

    def test_one_odd_session_file_does_not_fail_one_round(self):
        self.add()
        self.session(os.getpid(), pane="%1", statusUpdatedAt=int((time.time() - 200) * 1000))
        self.session(os.getppid(), pane="%2", statusUpdatedAt="not-a-number")
        self.session(4, pane="%3", status=None, statusUpdatedAt=None)
        with mock.patch("window.seats", lambda cfg: self.seat):
            loop.one_round()
        screen = eng.screen(eng.status())
        self.assertIn("unknown", screen)
        with eng.data() as db:
            got = eng.col(db, "SELECT member || ':' || mark FROM notice")
        self.assertIn("ada:ACT", got)

    def test_a_status_command(self):
        say = lambda s: loop.look({"state": [sys.executable, "-c", f"print({s!r})"], "pane": "%7"}, None)
        self.assertEqual(say("busy 1200 45.5"), dict(state="busy", since=None, used=1200, quota=45.5))
        self.assertEqual(say("idle ? ?"), dict(state="idle", since=None, used=0, quota=None, context_unknown=True))
        for bad in ("", "idle", "idle x y"): self.assertEqual(say(bad)["state"], "unreadable")
        self.assertEqual(loop.look({"state": ["/no/such/program"]}, None)["state"], "unreadable")
        self.assertIsNone(loop.look({"group": "red"}, None))              # nothing to look at


class Program(Case):
    def start(self, *a, **k):
        p = subprocess.Popen([sys.executable, os.path.join(ROOT, "eng", "eng.py"), *a], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env={**os.environ, "HOME": self.dir, **k})
        stop = p.terminate if a[0] == "run" and "--rounds" not in a else p.kill
        self.addCleanup(lambda: (p.poll() is None and stop(), p.communicate(timeout=20)))
        return p

    def until(self, f):
        end = time.time() + 20
        while not f():
            self.assertLess(time.time(), end, "nothing came"); time.sleep(0.05)

    def beat(self): return eng.status()["loop"]["beat"]

    def test_run_interrupt_with_piped_output(self):
        for args, status in ((("--rounds", "2"), 130), ((), 0)):
            with self.subTest(args=args):
                self.new_team(f"team{status}")
                p = self.start("run", *args)
                self.until(self.beat)
                p.send_signal(signal.SIGINT)
                self.assertEqual(p.communicate(timeout=10), ("", "aem run interrupted\n"))
                self.assertEqual(p.returncode, status)

    def test_other_commands_propagate_interrupts(self):
        with mock.patch("eng.status", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            eng.main(["status"])

    def test_one_loop_per_team(self):
        first = self.start("run"); self.until(self.beat)
        out = self.start("run", "--rounds", "1").communicate(timeout=20); self.assertIn("NOT DONE: the loop of this team runs already", out[1])
        self.new_team("two"); other = self.start("run", "--rounds", "1"); other.communicate(timeout=20); self.assertEqual(other.returncode, 0)
        os.environ["ENG_DIR"] = self.team; first.terminate()
        self.assertEqual(first.communicate(timeout=20), ("", ""))
        again = self.start("run", "--rounds", "1"); again.communicate(timeout=20); self.assertEqual(again.returncode, 0)

    def test_a_failed_round_is_written_down_and_the_next_comes(self):
        real, n = loop.one_round, []
        def flaky():
            n.append(1)
            if len(n) == 1: raise ValueError("oh")
            real()
        with mock.patch("loop.one_round", flaky), mock.patch("builtins.print"): loop.run(2, 0)
        with open(os.path.join(self.team, "loop.log")) as f: self.assertIn("FAILED ValueError: oh", f.read())
        self.assertTrue(self.beat())

    def test_a_folder_that_is_away_for_a_moment(self):
        real, n = loop.one_round, []
        def away():
            n.append(1)
            if len(n) == 2: os.rename(self.team + ".away", self.team)
            real()
            if len(n) == 1: os.rename(self.team, self.team + ".away"); raise OSError("oh")
        with mock.patch("loop.one_round", away), mock.patch("builtins.print"): loop.run(2, 0)
        self.assertEqual(len(n), 2)

    def test_a_wait_that_nobody_reads_loses_nothing(self):
        a = self.add(); self.gets("ada", a); self.done("ada", a, "RED")
        old = self.start("wait", "--from", "lead"); old.stdout.close(); old.stdout = None; old.wait(20); self.assertNotEqual(old.returncode, 0)
        self.assertIn("it is so", self.start("wait", "--json", "--from", "lead").communicate(timeout=20)[0])
        with eng.data() as db: self.assertEqual(eng.col(db, "SELECT count(*) FROM notice WHERE told IS NULL"), [0])

    def test_two_waits_bring_what_one_cannot_show(self):
        for n in range(12):
            a = self.add(); self.gets("ada", a); self.done("ada", a, "RED", f"fault number {n}")
        out = [self.start("wait", "--from", "lead").communicate(timeout=20)[0] for _ in range(2)]
        self.assertEqual([re.findall(r"fault number (\d+)", x) for x in out], [[str(n) for n in range(8)], [str(n) for n in range(8, 12)]])

    def test_wait_as_a_program(self):
        a = self.add(priority=1); self.gets("ada", a); self.done("ada", a, "RED"); self.start("run", "--rounds", "1").communicate(timeout=20)
        out = self.start("wait", "--from", "lead").communicate(timeout=20)[0]
        self.assertRegex(out, rf"^NOW decide: ada task {a}: RED: it is so \(.*\)")


if __name__ == "__main__":
    unittest.main()
