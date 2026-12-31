"""1115: fewer notices to the lead (free members, busy machines, WAIT HH:MM, NO GO, 30m summary, timed machine block)."""
import json, os, subprocess, sys, time, unittest

from test_eng import ROOT, Case, eng
from test_loop import Loop
from test_checks import CONTROL_SCRIPT
import loop

MIN = 60


class FewerNoticesConfigAndWait(Case):
    def test_config_validation_quiet_and_nogo_now(self):
        self.assertEqual(eng.VERSION, 7)
        cfg = eng.team()
        cfg["limits"]["quiet"] = "00:30-07:30"
        cfg["limits"]["nogo_now"] = ["release", "live DB", "schema"]
        eng.config("lead", json.dumps(cfg))
        self.assertEqual(eng.team()["limits"]["quiet"], "00:30-07:30")
        self.assertEqual(eng.team()["limits"]["nogo_now"], ["release", "live DB", "schema"])

        bad_quiet = eng.team()
        bad_quiet["limits"]["quiet"] = "not-a-window"
        self.no("limits.quiet", eng.config, "lead", json.dumps(bad_quiet))

        bad_nogo = eng.team()
        bad_nogo["limits"]["nogo_now"] = "release"
        self.no("limits.nogo_now", eng.config, "lead", json.dumps(bad_nogo))

        bad_nogo2 = eng.team()
        bad_nogo2["limits"]["nogo_now"] = ["ok", ""]
        self.no("limits.nogo_now", eng.config, "lead", json.dumps(bad_nogo2))

    def test_wait_hhmm_question_sets_not_before_keeps_member_and_machines(self):
        a = self.add("timed work", only=["ada"], machines=["bench"])
        b = self.add("next job", only=["ada"])
        self.gets("ada", a)
        self.assertEqual(self.used(), {"bench": a})

        target_hm = time.strftime("%H:%M", time.localtime(time.time() + 90 * MIN))
        expected_hm = eng.hm(eng.clock(target_hm))
        out = eng.report("ada", a, "QUESTION", f"WAIT {target_hm} waiting for window", self.file)
        self.assertIn(f"stored: task {a} WAIT", out)
        self.assertIn(f"Task {a} is READY, not before {expected_hm}", out)
        self.assertIn("bench stays yours", out)
        self.assertIn(f"YOUR TASK\nTask {b} ", out)

        ta = self.task(a)
        self.assertEqual(ta["state"], "READY")
        self.assertEqual(ta["member"], "ada")
        self.assertIsNotNone(ta["not_before"])
        self.assertEqual(self.used(), {"bench": a})
        with eng.data() as db:
            deferred = loop.value(db, "deferred") or {}
            self.assertEqual(deferred[str(a)]["file"], os.path.abspath(self.file))
            self.assertEqual(deferred[str(a)]["prefer"], "ada")

        # Invalid HH:MM falls back to normal QUESTION (WAITS).
        c = self.add("other", only=["ben"])
        self.gets("ben", c)
        out_bad = eng.report("ben", c, "QUESTION", "WAIT 99:99 bad time")
        self.assertIn(f"stored: task {c} QUESTION", out_bad)
        self.assertEqual(self.task(c)["state"], "WAITS")

    def test_escalate_flag_on_add_edit_and_report_validation(self):
        a = self.add("sensitive work", only=["ada"], needs_look=True, look_by=["ben"], escalate=True)
        self.assertIn("Escalate: yes", eng.show(a))
        self.edit(a, escalate=False)
        self.assertNotIn("Escalate: yes", eng.show(a))
        self.edit(a, escalate=True)
        self.assertIn("Escalate: yes", eng.show(a))

        self.gets("ada", a)
        self.no("--escalate is only for NOGO", eng.report, "ada", a, "DONE", "done", self.file, escalate=True)
        self.no("--escalate is only for NOGO", eng.report, "ada", a, "RED", "red", self.file, escalate=True)
        self.done("ada", a)

        look = a + 1
        out_next = eng.next_task("ben")
        self.assertIn("--escalate", out_next)
        self.no("--escalate is only for NOGO", eng.report, "ben", look, "GO", "ok", self.file, escalate=True)


class FewerNoticesLoop(Loop):
    def make_check(self, name="machines", initial=None):
        script = os.path.join(self.dir, f"check_{name}.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(CONTROL_SCRIPT)
        ctrl = os.path.join(self.dir, f"ctrl_{name}.json")
        dump = os.path.join(self.dir, f"dump_{name}.json")
        with open(ctrl, "w", encoding="utf-8") as f:
            json.dump(initial if initial is not None else {"mode": "ok", "out": {}}, f)
        cfg = eng.team()
        cfg.setdefault("checks", []).append(
            {"name": name, "run": [sys.executable, script, ctrl, dump], "every": 60, "timeout": 10}
        )
        eng.config("lead", json.dumps(cfg))
        return ctrl, dump

    def set_ctrl(self, ctrl, data):
        with open(ctrl, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def hhmm_at(self, offset_sec):
        return time.strftime("%H:%M", time.localtime(self.now + offset_sec))

    # --- Rule 1: Free members
    def test_1_single_free_member_is_told_once_no_repeat_when_unchanged(self):
        no = self.add("high only", level="high", only=["ada"], priority=3)
        self.now += loop.LEAD_QUIET + 10
        self.set("cleo", "idle", 4 * MIN)
        self.assertEqual(self.round(), [])
        got = self.round(1 * MIN)
        self.assertEqual(len(got), 1, got)
        self.assertIn(f"give work: cleo free 5 min (--only task {no} (high only) waits for ada, levels: low)", got[0][3])
        # Nothing changed over the next 60 min -> silent!
        self.assertEqual(self.round(30 * MIN), [])
        self.assertEqual(self.round(30 * MIN), [])

    def test_1_free_without_fitting_work_and_quiet_window(self):
        self.now += loop.LEAD_QUIET + 10
        self.set("cleo", "idle", 5 * MIN)
        got0 = self.round()
        self.assertEqual(len(got0), 1, got0)
        self.assertIn("cleo free", got0[0][3])
        self.set("dora", "idle", 5 * MIN)
        got = self.round(60)
        self.assertEqual(len(got), 1, got)
        self.assertIn("free without fitting work: dora", self.log())
        self.assertIn("cleo free", got[0][3])
        self.assertIn("dora free", got[0][3])

        # READY tasks that fit only others don't help them.
        self.set("cleo", "busy", 0, wrote=self.now); self.set("dora", "busy", 0, wrote=self.now); self.round(60)
        t1 = self.add("high only 1", level="high", only=["ada"], priority=3)
        t2 = self.add("high only 2", level="high", only=["ada"], priority=3)
        self.now += loop.LEAD_QUIET + 10
        self.set("cleo", "idle", 5 * MIN); self.set("dora", "idle", 5 * MIN)
        self.assertEqual(len(self.round()), 1)
        self.set("cleo", "busy", 0, wrote=self.now); self.set("dora", "busy", 0, wrote=self.now); self.round(loop.SETTLE)

        # In planned quiet time this is switched off (both same-day and overnight windows).
        self.edit(t1, state="DROPPED")
        self.edit(t2, state="DROPPED")
        start_hm = self.hhmm_at(-60 * MIN)
        end_hm = self.hhmm_at(60 * MIN)
        cfg = eng.team()
        cfg["limits"]["quiet"] = f"{start_hm}-{end_hm}"
        eng.config("lead", json.dumps(cfg))
        self.now += loop.LEAD_QUIET + 10
        self.set("cleo", "idle", 5 * MIN); self.set("dora", "idle", 5 * MIN)
        self.assertEqual(self.round(), [])
        self.assertTrue(loop.in_quiet_time(cfg, self.now))

        # Outside quiet window -> wakes immediately!
        cfg["limits"]["quiet"] = f"{self.hhmm_at(120 * MIN)}-{self.hhmm_at(180 * MIN)}"
        eng.config("lead", json.dumps(cfg))
        self.assertFalse(loop.in_quiet_time(cfg, self.now))
        got2 = self.round(60)
        self.assertEqual(len(got2), 1, got2)

    def test_1_free_member_lacks_decision_wakes_now(self):
        # Case A: a P2 RED wakes at once. The member it leaves free is told again only after FREE_AGAIN without a decision.
        a = self.add("p2 work", priority=2, only=["ben"])
        self.gets("ben", a)
        self.done("ben", a, "RED", "needs guidance")
        self.assertIn("needs guidance", self.round()[0][3])
        self.set("ben", "idle", 5 * MIN)
        self.assertEqual(self.round(loop.LEAD_QUIET + 10), [])
        got = self.round(loop.FREE_AGAIN)
        self.assertEqual(len(got), 1, got)
        self.assertIn("free member lacks decision", self.log())

        # Case B: P1 READY task blocked by --only (ada busy > 20m) wakes again for cleo, whom the lead already knows.
        self.edit(a, state="DROPPED")
        self.set("ben", "busy", 0, wrote=self.now)
        busy_ada = self.add("ada long", level="high", only=["ada"], minutes=60)
        self.gets("ada", busy_ada); self.set("ada", "busy", 0, wrote=self.now)
        p3 = self.add("p3 only ada", level="low", priority=3, only=["ada"])
        self.now += loop.LEAD_QUIET + 10
        self.set("cleo", "idle", 5 * MIN)
        self.assertIn(f"task {p3}", self.round()[0][3])

        p1 = self.add("p1 only ada", level="low", priority=1, only=["ada"])
        self.assertEqual(self.round(loop.LEAD_QUIET + 10), [])                  # not so soon after the last notice
        got_p1 = self.round(loop.FREE_AGAIN)
        self.assertEqual(len(got_p1), 1, got_p1)
        self.assertIn(f"task {p1}", got_p1[0][3])
        self.assertIn("free member lacks decision", self.log())

        # If ada is due within 20 min, p1 is no reason: cleo is only free without fitting work.
        self.set("cleo", "busy", 0, wrote=self.now); self.round(60)
        with eng.data() as db:
            eng.put(db, busy_ada, due=self.now + 10 * MIN)
        self.set("cleo", "idle", 5 * MIN)
        self.assertEqual(len(self.round(60)), 1)
        self.assertIn("reason: free without fitting work: cleo", self.log().rpartition("BATCH")[2])

    # --- Rule 2: Busy machine summary + P1 stuck 10 min escalates NOW
    def test_2_p1_stuck_10m_on_busy_machine_escalates_now_while_p2_stays_summary(self):
        ctrl, _ = self.make_check("machines", {"mode": "ok", "out": {"busy": {"bench": "external run"}}})
        p2 = self.add("p2 on bench", priority=2, machines=["bench"], only=["ben"])
        p1 = self.add("p1 on bench", priority=1, machines=["bench"], only=["ada"])
        self.now += loop.LEAD_QUIET + 10

        # Busy at t=0: silent at 0m and 9m (not NOW yet).
        self.assertEqual(self.round(), [])
        self.assertEqual(self.round(9 * MIN), [])

        # At 10m: P1 task stuck 10 min escalates to NOW naming task, machine, and reason (NOT P2)!
        got = self.round(MIN)
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0][0], "NOW")
        self.assertIn(f"P1 task {p1} stuck 10 min: bench is busy (external run)", got[0][3])
        self.assertNotIn(f"task {p2}", got[0][3])

        # Once warned, does not repeat while still stuck.
        self.assertEqual(self.round(5 * MIN), [])

        # Future not_before P1 task is NOT considered stuck.
        p1_later = self.add("p1 later", priority=1, machines=["bench"], only=["cleo"], not_before=self.hhmm_at(60 * MIN))
        self.assertEqual(self.round(11 * MIN), [])
        self.assertNotIn(f"P1 task {p1_later}", self.log())

    # --- Rule 3: WAIT HH:MM question does not wake lead
    def test_3_wait_hhmm_goes_to_summary_and_legacy_wait_question_too(self):
        a = self.add("waiter", priority=1, only=["ada"])
        self.gets("ada", a)
        target_hm = self.hhmm_at(90 * MIN)
        eng.report("ada", a, "QUESTION", f"WAIT {target_hm} paused", self.file)

        # Direct clear accepts WAIT report without requiring eng save.
        os.utime(self.file, (self.now, self.now))
        with eng.data() as db:
            rep = loop.direct_clear_report(db, "ada", dict(since=self.now + 5, asked=self.now - 10), self.now + 5)
        self.assertEqual(rep, os.path.abspath(self.file))

        # Does NOT wake lead at once; rides in 30-min summary under know:.
        self.assertEqual(self.round(), [])
        got = self.round(loop.LATER)
        self.assertEqual(len(got), 1, got)
        self.assertIn("know:", got[0][3])
        self.assertNotIn("decide:", got[0][3])
        self.assertIn(f"WAIT: WAIT {target_hm}", got[0][3])

        # Legacy QUESTION row starting with WAIT HH:MM in DB also goes to LATER (not NOW).
        b = self.add("legacy", priority=1, only=["ben"])
        self.gets("ben", b)
        with eng.data() as db:
            eng.store(db, b, "QUESTION", "ben", f"WAIT {target_hm}", self.file)
        self.assertEqual(self.round(60), [])

    # --- Rule 4: NO GO escalation rules
    def test_4_every_nogo_comes_at_once(self):
        # First and second, any priority, with and without the options that escalated it before.
        cfg = eng.team()
        cfg["limits"]["nogo_now"] = ["release"]
        eng.config("lead", json.dumps(cfg))
        for priority, more in ((1, {}), (3, {}), (2, dict(escalate=True))):
            with self.subTest(priority=priority, **more):
                work = self.add("sample", priority=priority, only=["ada"], needs_look=True, look_by=["ben"], **more)
                for line in ("first gap", "second gap"):
                    eng.next_task("ada", work); self.done("ada", work)
                    eng.next_task("ben", work + 1); eng.report("ben", work + 1, "NOGO", line, self.file)
                    got = self.round(60)
                    self.assertEqual(len(got), 1, got)
                    self.assertIn("decide:", got[0][3])
                    self.assertIn(f"NO GO: {line}", got[0][3])
                self.edit(work + 1, state="DROPPED"); self.edit(work, state="DROPPED")

    # --- Rule 5: 30-min summary only when changed, and never < 30m after prior notice
    def test_5_idle_ok_expiry_is_told_once_after_an_urgent_notice(self):
        # Quiet team -> 0 notices across 2 hours.
        self.assertEqual(self.round(), [])
        self.assertEqual(self.round(60 * MIN), [])
        self.assertEqual(self.round(60 * MIN), [])

        # Urgent QUESTION fires at t0 while cleo is idle-ok (idle 60m already); idle-ok expires 5m later.
        self.set("cleo", "idle", 60 * MIN)
        eng.idle_ok("lead", "cleo", self.hhmm_at(5 * MIN), "waiting")
        self.add("high only", level="high", only=["ada"], priority=3)
        q = self.add("q", only=["ben"]); self.gets("ben", q)
        eng.report("ben", q, "QUESTION", "proceed?")
        got1 = self.round(60)
        self.assertEqual(len(got1), 1, got1)

        # 5 min later cleo's idle-ok expires: now it is free without fitting work.
        got2 = self.round(5 * MIN)
        self.assertEqual(len(got2), 1, got2)
        self.assertIn("cleo free", got2[0][3])
        self.assertEqual(self.round(30 * MIN), [])

    # --- Rule 6: Timed task blocked by a machine -> NOW 5 min BEFORE start naming machine & holder
    def test_6_timed_task_blocked_by_machine_warns_5m_before_and_overdue(self):
        holder = self.add("old run", machines=["bench"], only=["ben"], minutes=60)
        self.gets("ben", holder)
        self.set("ben", "busy", 0, wrote=self.now)

        timed = self.add("timed run", priority=1, machines=["bench"], only=["ada"], not_before=self.hhmm_at(15 * MIN))
        self.now += loop.LEAD_QUIET + 10

        # 6 min before start: silent.
        self.assertEqual(self.round(5 * MIN), [])

        # 5 min before start (within TIMED_MACHINE_WARN): immediate NOW naming machine, holder task, and member!
        got = self.round(3 * MIN)
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0][0], "NOW")
        self.assertIn("decide:", got[0][3])
        self.assertIn(f"timed task {timed} (P1)", got[0][3])
        self.assertIn("blocked by bench", got[0][3])
        self.assertIn(f"held by task {holder} (ben, RUNNING", got[0][3])

        # Does not spam every minute while same holder holds it.
        self.assertEqual(self.round(2 * MIN), [])
        self.assertEqual(self.round(5 * MIN), [])

        # Overdue timed task blocked by a lead machine hold -> NOW naming lead hold!
        eng.free("ben", "bench")
        self.done("ben", holder)
        self.round(60)
        eng.hold_machine("lead", "bench", self.hhmm_at(30 * MIN), "manual check")
        got_hold = self.round(60)
        self.assertEqual(len(got_hold), 1, got_hold)
        self.assertIn(f"timed task {timed} (P1) due at", got_hold[0][3])
        self.assertIn("blocked by bench: held by lead", got_hold[0][3])
        self.assertIn("manual check", got_hold[0][3])

        # Overdue timed task blocked by check-reported busy machine -> NOW naming busy reason!
        eng.hold_machine("lead", "bench", off=True)
        self.make_check("machines", {"mode": "ok", "out": {"busy": {"bench": "external probe"}}})
        got_busy = self.round(60)
        self.assertEqual(len(got_busy), 1, got_busy)
        self.assertIn("blocked by bench: busy (external probe)", got_busy[0][3])

        # Control: timed task whose dependency is NOT done does NOT fire timed-machine warning.
        dep = self.add("unfinished dep", only=["dora"])
        self.gets("dora", dep)
        t_dep = self.add("after dep", priority=1, machines=["bench"], after=[dep], not_before=self.hhmm_at(2 * MIN))
        self.assertEqual(self.round(60), [])
        self.assertNotIn(f"timed task {t_dep}", self.log())


if __name__ == "__main__":
    unittest.main()
