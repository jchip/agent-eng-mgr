"""Second round of repairs (902): no gap, bottleneck, one told report, look level, plain status, stats, next --task."""
import json, os, re, time, unittest

from test_eng import Case, eng
from test_loop import Loop
from test_send import SendLoop
import loop

MIN = 60


class NoGap(Case):
    def members(self, who, **k):
        cfg = eng.team(); cfg["members"][who].update(k); eng.config("lead", json.dumps(cfg))

    def states(self, who, used):
        with eng.data() as db:
            loop.value(db, "states", {who: dict(state="busy", since=time.time(), used=used)})

    def test_done_prints_the_next_task_to_a_member_with_a_send_command(self):
        self.members("ada", send=["/bin/echo"])
        a, b = self.add(), self.add(); self.gets("ada", a)
        self.assertIn(f"YOUR TASK\nTask {b} ", self.done("ada", a))
        self.assertEqual(self.task(b)["state"], "RUNNING")

    def test_done_prints_the_next_task_when_the_context_is_under_its_limit(self):
        self.members("ada", context=100_000)
        a, b = self.add(), self.add(); self.gets("ada", a); self.states("ada", 50_000)
        self.assertIn(f"YOUR TASK\nTask {b} ", self.done("ada", a))

    def test_done_prints_no_task_when_the_context_is_over_its_limit(self):
        self.members("ada", context=100_000)
        a, b = self.add(), self.add(); self.gets("ada", a); self.states("ada", 150_000)
        out = self.done("ada", a)
        self.assertNotIn("YOUR TASK", out); self.assertIn("context", out)
        self.assertEqual(self.task(b)["state"], "READY")
        self.assertIn(f"YOUR TASK\nTask {b} ", eng.next_task("ada"))            # after the clear it asks


    def test_no_clear_is_promised_to_a_member_that_waits(self):
        self.members("ada", context=100_000)
        a, b, c = self.add(), self.add(), self.add(); self.gets("ada", a); self.states("ada", 150_000)
        self.assertIn(f"YOUR TASK\nTask {b} ", eng.report("ada", a, "QUESTION", "which?"))
        self.assertIn(f"YOUR TASK\nTask {c} ", self.done("ada", b))              # task a still waits, so eng clears nothing


class WaitsForAnswer(Loop):
    def test_the_next_line_is_typed_to_a_member_with_an_open_question_only(self):
        a = self.add(only=["ada"]); self.gets("ada", a); eng.report("ada", a, "QUESTION", "which?")
        b = self.add(); self.set("ada", "idle", 130)
        got = self.round()
        self.assertIn(("ACT", "ada", b), [n[:3] for n in got], got)
        self.assertIn(f"WOULD type to ada task {b}", self.log())
        self.assertEqual(self.task(a)["state"], "WAITS")
        # a stop (hold) still keeps every line away
        self.edit(a, hold="wait for the lead"); self.set("ada", "idle", 300)
        got = self.round(300)
        self.assertNotIn("ACT", [n[0] for n in got if n[1] == "ada"], got)

    def test_save_and_clear_are_still_never_typed_to_it(self):
        cfg = eng.team(); cfg["members"]["ada"]["context"] = 150_000; eng.config("lead", json.dumps(cfg))
        a = self.add(only=["ada"]); self.gets("ada", a); eng.report("ada", a, "QUESTION", "which?")
        self.set("ada", "idle", 130, used=900000)
        got = self.round()
        self.assertTrue(any("AEM types no save" in n[3] for n in got), got)
        self.assertFalse(any(n[0] == "ACT" and "eng save" in n[3] for n in got), got)


class WaitsWithSend(SendLoop):
    """The send command of a member may clear its context first (agy does), so a member that waits never gets it."""
    def test_nothing_is_sent_to_a_member_with_an_open_question(self):
        hit = os.path.join(self.dir, "hit")
        self.set_member("ada", state=self.state_cmd("idle 0 90.0"), send=[self.script("snd.sh", f"cat >> {hit}; echo started")])
        a = self.add(only=["ada"]); self.gets("ada", a); eng.report("ada", a, "QUESTION", "which?")
        self.edit(a, only=["ada"]); b = self.add(only=["ada"]); loop.mode("lead", "live")
        for _ in range(6): self.round(130)
        self.assertFalse(os.path.exists(hit))
        self.edit(a, state="DROPPED"); self.round(10); self.round(130)          # the control: it waits no more
        self.assertEqual(self.read_text(hit).splitlines(), [loop.line("next", "ada")])
        self.assertEqual(self.task(b)["state"], "READY")


class FreeOnce(Loop):
    """Under 1115: 1 free member goes into 30-min summary if something changed; half team free with nothing READY wakes at once."""
    def setUp(self):
        super().setUp()
        self.now += loop.LEAD_QUIET + 10

    def texts(self, found): return [n[3] for n in found if n[0] == "NOW"]

    def test_the_same_free_member_is_told_once_in_summary_and_half_team_repeats_after_20m(self):
        self.set("cleo", "idle", loop.FREE_WAIT + 60)
        self.set("dora", "idle", loop.FREE_WAIT + 60)                           # 2 of 4 = half team, nothing READY
        first = self.texts(self.round()); self.assertEqual(len(first), 1, first); self.assertIn("cleo", first[0])
        told = []
        for _ in range(3):                                                      # 15 minutes (< FREE_AGAIN 20 min)
            told += self.texts(self.round(300))
        self.assertEqual(told, [])
        again = self.texts(self.round(300)); self.assertEqual(len(again), 1, again); self.assertIn("cleo", again[0])

    def test_a_new_free_member_consolidates_all_free_members(self):
        self.add(level="high", only=["ada"], priority=3)
        self.add(level="high", only=["ada"], priority=3)
        self.now += loop.LEAD_QUIET + 10
        self.set("cleo", "idle", loop.LATER); self.round()
        self.set("dora", "idle", loop.LATER)
        got = self.texts(self.round(loop.LATER)); self.assertEqual(len(got), 1, got)
        self.assertIn("dora", got[0]); self.assertIn("cleo", got[0])
        # Nothing new -> silent on next 30m.
        self.assertEqual(self.texts(self.round(loop.LATER)), [])

    def test_old_free_ok_warns_and_has_no_effect(self):
        cfg = eng.team(); cfg["members"]["cleo"]["free_ok"] = True
        self.assertIn("WARNING: free_ok", eng.config("lead", json.dumps(cfg)))
        self.set("cleo", "idle", loop.LATER)
        got = self.texts(self.round()); self.assertEqual(len(got), 1, got); self.assertIn("cleo", got[0])
        self.assertRegex(eng.status()["plain"]["cleo"], r"^free since")
        cfg["members"]["cleo"]["free_ok"] = "yes"
        self.no("free_ok", eng.config, "lead", json.dumps(cfg))

    def test_a_free_member_is_told_again_when_it_was_busy_between(self):
        self.set("cleo", "idle", loop.FREE_WAIT + 60)
        self.set("dora", "idle", loop.FREE_WAIT + 60); self.round()
        self.set("cleo", "busy", 0, wrote=self.now); self.round(60)
        self.set("cleo", "idle", loop.FREE_WAIT + 5); got = self.texts(self.round(loop.FREE_WAIT + 60))
        self.assertEqual(len(got), 1, got)

    def test_unblock_names_only_a_task_that_waits_for_the_lead(self):
        a = self.add(only=["ben"], level="medium"); self.gets("ben", a)
        self.add(level="low", after=[a]); self.now += loop.LEAD_QUIET + 10
        self.set("cleo", "idle", loop.FREE_WAIT + 60)
        self.set("dora", "idle", loop.FREE_WAIT + 60)                           # half team free, nothing assignable READY
        got = self.texts(self.round()); self.assertEqual(len(got), 1, got)
        self.assertNotIn("unblock", got[0])                                     # a RUNS: nobody can speed it up
        eng.report("ben", a, "QUESTION", "which?")
        self.set("cleo", "idle", loop.FREE_WAIT + 4000)
        self.set("dora", "idle", loop.FREE_WAIT + 4000)
        got = self.texts(self.round(3700)); self.assertTrue(got, got)
        self.assertIn(f"unblock task {a}", " ".join(got))


class AnswerTyped(Loop):
    """Finding 15, for members without a send command only (not agy members): an answer is a new handout."""
    def go(self, state):
        a = self.add(only=["ada"]); self.gets("ada", a); self.set("ada", "idle", 3600)
        self.one(self.round(130), "ACT", "ada", a, "Run: eng next")                # the first handout
        eng.report("ada", a, state, "it is wrong", self.file if state == "RED" else "")
        self.round(60)                                                          # the lead hears of it
        eng.answer("lead", a, "try C")
        self.assertEqual(self.task(a)["state"], "RUNNING")
        return a

    def test_an_answer_to_a_red_is_typed_once_to_the_idle_member(self):
        a = self.go("RED")
        self.one(self.round(130), "ACT", "ada", a, "Run: eng next")
        self.assertEqual(self.round(60), [])                                    # once, not twice
        self.assertEqual(self.log().count(f"WOULD type to ada task {a}"), 2)

    def test_an_answer_to_a_question_is_typed_once_to_the_idle_member(self):
        a = self.go("QUESTION")
        self.one(self.round(130), "ACT", "ada", a, "Run: eng next")
        self.assertEqual(self.round(60), [])

    def test_idle_with_a_task_is_told_only_when_the_line_did_not_help(self):
        a = self.go("RED")
        self.round(130)
        got = self.round(loop.TELL)
        self.one(got, "NOW", None, None, f"ada task {a}: idle for")


class SecondTask(Loop):
    def test_an_open_question_does_not_hide_the_idle_alert_of_a_second_task(self):
        a = self.add(only=["ada"]); self.gets("ada", a); eng.report("ada", a, "QUESTION", "which?")
        b = self.add(only=["ada"]); self.gets("ada", b)
        self.set("ada", "idle", loop.TELL + 60)
        got = self.round(loop.TELL + 60)
        self.assertTrue(any(n[0] == "NOW" and f"ada task {b}: idle for" in n[3] for n in got), got)
        self.assertRegex(eng.status()["plain"]["ada"], rf"task {b}")


class Bottleneck(Loop):
    def setup_team(self, priority=1):
        """ada and dora (the only members of level high) are busy. ben and cleo are free."""
        x, y = self.add(only=["ada"]), self.add(only=["dora"]); self.gets("ada", x); self.gets("dora", y)
        self.t = self.add(priority=priority, level="high")
        for who in ("ada", "dora"): self.set(who, "busy", 100, wrote=self.now)
        for who in ("ben", "cleo"): self.set(who, "idle", 10)

    def seen(self, found):
        with eng.data() as db:
            texts = [b["text"] for b in loop.value(db, "batch") or [] if b["key"].startswith("bottleneck")]
            texts += [n["text"] for n in db.execute("SELECT * FROM notice WHERE types IS NULL")]
        return [t for t in texts + [n[3] for n in found] if f"task {self.t} " in t and "bottleneck" in t]

    def run_rounds(self, minutes):
        found = []
        for _ in range(minutes):
            for who in ("ada", "dora"): self.set(who, "busy", 100, wrote=self.now)
            for who in ("ben", "cleo"): self.set(who, "idle", 10)
            found += self.round(60)
        return found

    def test_after_15_minutes_it_goes_into_the_batch_with_what_would_free_it(self):
        self.setup_team()
        self.assertEqual(self.seen(self.run_rounds(13)), [])
        got = self.seen(self.run_rounds(4))
        self.assertTrue(got, "no bottleneck")
        self.assertIn("busy", got[0])
        self.assertIn("What would free it: another member of level high", got[0])
        self.assertNotIn("ben", got[0])

    def test_a_taken_machine_is_named(self):
        self.setup_team()
        self.edit(self.t, machines=["bench"]); h = self.add(machines=["bench"], only=["cleo"]); self.gets("cleo", h)
        got = self.seen(self.run_rounds(17))
        self.assertTrue(got, "no bottleneck"); self.assertIn(f"a machine (bench belongs to task {h})", got[0])

    def test_priority_3_is_no_bottleneck(self):
        self.setup_team(priority=3)
        self.assertEqual(self.seen(self.run_rounds(20)), [])

    def test_a_free_member_that_fits_means_no_bottleneck(self):
        self.setup_team()
        self.set("ben", "idle", 10)
        cfg = eng.team(); cfg["members"]["ben"]["levels"].append("high"); eng.config("lead", json.dumps(cfg))
        self.assertEqual(self.seen(self.run_rounds(20)), [])


class OneReport(Loop):
    def told(self, text):
        with eng.data() as db:
            return [b for b in loop.value(db, "batch") or [] if b["text"].startswith(text)]

    def test_the_same_report_twice_in_5_minutes_is_stored_and_told_once(self):
        a = self.add(); self.gets("ada", a)
        self.done("ada", a, "GREEN", "step one"); self.now += 60
        self.done("ada", a, "GREEN", "step one")
        with eng.data() as db: stored = eng.col(db, "SELECT count(*) FROM report WHERE task = ?", a)[0]
        self.assertEqual(stored, 2)
        self.round(); self.assertEqual(len(self.told("GREEN: step one")), 1)
        self.now += 6 * MIN; self.done("ada", a, "GREEN", "step one")           # later, it is told again
        self.round(); self.assertEqual(len(self.told("GREEN: step one")), 2)
        self.now += 60; self.done("ada", a, "GREEN", "step two")                # another line is another report
        self.round(); self.assertEqual(len(self.told("GREEN: step two")), 1)


    def test_the_same_words_after_an_answer_are_told_again(self):
        for state in ("QUESTION", "RED"):
            a = self.add(only=["ada"]); self.gets("ada", a); text = f"{state} same words"
            for _ in range(2):
                eng.report("ada", a, state, text, self.file); self.round(60)
                eng.answer("lead", a, "try again"); self.now += 30
            with eng.data() as db:
                told = eng.col(db, "SELECT text FROM notice WHERE types IS NULL") + [b["text"] for b in loop.value(db, "batch") or []]
            self.assertEqual(sum(t.count(text) for t in told), 2, told)
            self.edit(a, state="DROPPED")


class LookLevel(Case):
    def look_of(self, a):
        with eng.data() as db:
            no = eng.col(db, "SELECT task FROM task_looks_at WHERE other = ?", a)[0]
        return self.task(no)

    def test_the_look_has_the_level_of_the_work(self):
        for level in ("low", "high"):
            a = self.add(level=level, needs_look=True, only=["ada"]); self.gets("ada", a); self.done("ada", a)
            self.assertEqual(self.look_of(a)["level"], level)

    def test_look_level_overrides_it(self):
        a = self.add(level="high", needs_look=True, look_level="low", only=["ada"]); self.gets("ada", a); self.done("ada", a)
        self.assertEqual(self.look_of(a)["level"], "low")
        self.assertIn("Look level: low", eng.show(a))
        self.no("unknown level", self.add, look_level="nope")
        b = self.add(level="high", needs_look=True, only=["ada"]); self.edit(b, look_level="medium")
        self.gets("ada", b); self.done("ada", b); self.assertEqual(self.look_of(b)["level"], "medium")


class PlainStatus(Loop):
    def plain(self):
        return eng.status()["plain"]

    def test_idle_with_a_task_counts_from_the_handoff_or_later_idle_time(self):
        a = self.add(only=["ada"])
        first = self.now
        old_observation = {"state": "idle", "since": first - 20 * MIN, "used": 0}
        with eng.data() as db:
            loop.value(db, "states", {"ada": old_observation})
        self.gets("ada", a)
        self.now = first + loop.REMIND - 1
        self.assertIn(f"works on task {a}, since {eng.hm(first)}", eng.screen(eng.status()))
        self.now = first + loop.REMIND
        self.edit(a, title="updated title")
        self.assertEqual(self.plain()["ada"], f"waits, idle with task {a}, since {eng.hm(first)}")

        eng.report("ada", a, "QUESTION", "which one?")
        self.now += 5 * MIN
        resumed = self.now
        eng.answer("lead", a, "the first one")
        self.assertEqual(self.plain()["ada"], f"works on task {a}, since {eng.hm(resumed)}")
        later_idle = self.now + MIN
        with eng.data() as db:
            loop.value(db, "states", {"ada": {**old_observation, "since": later_idle}})
        self.now = later_idle + loop.REMIND
        self.assertEqual(self.plain()["ada"], f"waits, idle with task {a}, since {eng.hm(later_idle)}")

    def test_works_waits_free(self):
        a = self.add(only=["ada"]); self.gets("ada", a)
        q = self.add(only=["ben"]); self.gets("ben", q); eng.report("ben", q, "QUESTION", "which one?")
        self.add(level="high")
        self.set("ada", "busy", 60, wrote=self.now); self.set("ben", "idle", 600)
        self.set("cleo", "idle", 900); self.set("dora", "waiting", 300)
        self.round()
        p = self.plain()
        self.assertRegex(p["ada"], r"^works")
        self.assertRegex(p["ben"], rf"^waits for the lead's answer on task {q}, since \d\d:\d\d")
        self.assertRegex(p["cleo"], rf"^free since {eng.hm(self.now - 900)}, no task fits: .*level")
        self.assertRegex(p["dora"], rf"^waits for an open dialog, since {eng.hm(self.now - 300)}")
        text = eng.screen(eng.status())
        self.assertIn("free since", text); self.assertIn("works", text)

    def test_free_with_nothing_ready(self):
        self.set("cleo", "idle", 900); self.round()
        self.assertRegex(self.plain()["cleo"], rf"^free since {eng.hm(self.now - 900)}, no task is READY")

    def test_waits_for_its_own_command_and_out(self):
        a = self.add(only=["ada"]); self.gets("ada", a); self.set("ada", "shell", 120)
        eng.out("lead", "ben", "away"); self.set("ben", "idle", 10); self.round()
        self.assertRegex(self.plain()["ada"], rf"^waits for a command of its own, task {a}, since {eng.hm(self.now - 120)}")
        self.assertRegex(self.plain()["ben"], r"^out: away")


class Stats(Loop):
    def test_time_worked_waited_free_and_done(self):
        a = self.add(only=["ada"]); self.gets("ada", a)
        self.now += 20 * MIN; eng.report("ada", a, "QUESTION", "which?")
        self.round()                                                            # the lead is told
        self.now += 10 * MIN; eng.answer("lead", a, "this one")
        self.now += 10 * MIN; self.done("ada", a)
        self.now += 10 * MIN
        out = eng.stats(1)
        row = {m.group(1): m.groups()[1:] for m in re.finditer(r"^(\w+)\s+(\d+) min\s+(\d+) min\s+(\d+) min\s+(\d+)\s+([\d.]+)\s*$", out, re.M)}
        self.assertEqual(row["ada"][:4], ("30", "10", "10", "1"), out)
        self.assertEqual(row["ben"][:4], ("0", "0", "50", "0"), out)
        self.assertRegex(out, r"notices to the lead: 1 in 0.8 hours, 1.2 per hour")

    def test_a_hold_is_not_worked_time(self):
        a = self.add(only=["ada"]); self.gets("ada", a)
        self.now += 10 * MIN; self.edit(a, hold="wait")
        self.now += 50 * MIN
        self.assertRegex(eng.stats(2), r"(?m)^ada\s+10 min\s+0 min\s+")

    def test_the_hours_cut_the_window(self):
        a = self.add(only=["ada"]); self.gets("ada", a)
        self.now += 3 * 3600; self.done("ada", a)
        out = eng.stats(1)
        self.assertRegex(out, r"(?m)^ada\s+60 min\s+0 min\s+0 min\s+1\s")
        self.assertRegex(out, r"(?m)^ben\s+0 min\s+0 min\s+60 min\s+0\s")
        self.assertRegex(eng.stats(4), r"(?m)^ada\s+180 min\s+0 min\s+0 min\s+1\s")


class NextTask(Case):
    def test_exactly_this_task(self):
        s1, s2 = self.add(side=True), self.add(side=True)
        out = eng.next_task("ada", s2)
        self.assertIn(f"YOUR TASK\nTask {s2} ", out)
        self.assertEqual((self.task(s1)["state"], self.task(s2)["state"]), ("READY", "RUNNING"))

    def test_a_side_task_beside_a_main_task(self):
        a = self.add(); self.gets("ada", a)
        s1, s2 = self.add(side=True), self.add(side=True)
        out = eng.next_task("ada", s2)
        self.assertIn(f"ALSO YOURS, A SIDE TASK\nTask {s2} ", out)
        self.assertEqual(self.task(s1)["state"], "READY")

    def test_refused_when_it_may_not_have_it(self):
        a = self.add(only=["ben"]); self.no("for somebody else", eng.next_task, "ada", a)
        b = self.add(); self.gets("ada", b); c = self.add()
        self.no(f"task {b} runs with you", eng.next_task, "ada", c)
        self.assertEqual(self.task(c)["state"], "READY")
        self.no("no task 99", eng.next_task, "ada", 99)
        self.assertEqual(self.task(a)["state"], "READY")

    def test_the_task_it_has_is_shown_again(self):
        a = self.add(); self.gets("ada", a)
        self.assertIn(f"Task {a} ", eng.next_task("ada", a))

    def test_the_command_line(self):
        s1, s2 = self.add(side=True), self.add(side=True)
        a = eng.parser().parse_args(["next", "--task", str(s2), "--from", "ada"])
        self.assertEqual(a.task, s2)
        self.assertIn(f"Task {s2} ", eng.do("next", "ada", {"task": s2}))


if __name__ == "__main__":
    unittest.main()
