"""992 (finding 20): 5/20 min free notices, batched free + actionable tasks, free_ok removed, and eng idle-ok."""
import json, os, re, subprocess, sys, time, unittest
from unittest.mock import patch

from test_eng import ROOT, Case, eng
from test_loop import Loop
import loop


class IdleOkCommand(Case):
    def hhmm(self, offset_sec):
        return time.strftime("%H:%M", time.localtime(time.time() + offset_sec))

    def test_idle_ok_validation_45_min_cap_and_off(self):
        self.assertEqual(eng.VERSION, 7)
        ok_time = self.hhmm(30 * 60)
        too_far = self.hhmm(46 * 60)
        past = self.hhmm(-5 * 60)

        self.no("only lead", eng.idle_ok, "ada", "cleo", ok_time, "waiting")
        self.no("not a member", eng.idle_ok, "lead", "nobody", ok_time, "waiting")
        self.no("not a member", eng.idle_ok, "lead", "all", ok_time, "waiting")
        self.no("needs --until", eng.idle_ok, "lead", "cleo", None, "waiting")
        self.no("needs a reason", eng.idle_ok, "lead", "cleo", ok_time, "")
        self.no("needs a reason", eng.idle_ok, "lead", "cleo", ok_time, "   ")
        self.no("not a time", eng.idle_ok, "lead", "cleo", "soon", "waiting")
        self.no("at most 45 minutes", eng.idle_ok, "lead", "cleo", too_far, "waiting")
        self.no("at most 45 minutes", eng.idle_ok, "lead", "cleo", past, "waiting")
        self.no("either --off", eng.idle_ok, "lead", "cleo", ok_time, "waiting", off=True)

        # Exactly 45 minutes ahead is accepted.
        at_cap = self.hhmm(45 * 60)
        shown_cap = eng.hm(eng.clock(at_cap))
        out = eng.idle_ok("lead", "cleo", at_cap, "waiting for build")
        self.assertIn(f"cleo is idle-ok until {shown_cap}: waiting for build", out)
        st = eng.status()
        self.assertIn("cleo", st["idle_ok"])
        self.assertEqual(st["idle_ok"]["cleo"]["why"], "waiting for build")

        # --off ends it cleanly.
        off_out = eng.idle_ok("lead", "cleo", off=True)
        self.assertIn("cleo is no longer idle-ok", off_out)
        self.assertEqual(eng.status()["idle_ok"], {})

    def test_idle_ok_refusal_shows_latest_allowed_minute(self):
        for start, limit, latest, too_late in (
            ((14, 0, 0), 45, "14:45", "14:46"),
            ((23, 30, 27), 45, "00:15", "00:16"),
            ((14, 0, 0), 20, "14:20", "14:21"),
        ):
            now = time.mktime((2025, 1, 15, *start, 0, 0, -1))
            with self.subTest(start=start, limit=limit), patch("time.time", return_value=now), \
                    patch.object(eng, "MAX_IDLE_OK", limit * 60):
                eng.idle_ok("lead", "cleo", latest, "waiting")
                self.no(rf"^idle-ok is at most 45 minutes ahead \(latest {latest}\)$",
                        eng.idle_ok, "lead", "cleo", too_late, "waiting")

    def test_idle_ok_cli_and_config_limits_validation(self):
        def run(*a, ok=True):
            r = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), *a],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode == 0, ok, r.stderr)
            return r.stdout + r.stderr

        until = self.hhmm(25 * 60)
        shown = eng.hm(eng.clock(until))
        out = run("idle-ok", "cleo", "--until", until, "waiting for run", "--from", "lead")
        self.assertIn(f"cleo is idle-ok until {shown}: waiting for run", out)
        eng.out("lead", "ben", "away")
        scr = run("status")
        self.assertRegex(scr, rf"idle-ok/out:.*cleo idle-ok since \d\d:\d\d until {re.escape(shown)} \(waiting for run\).*ben out \(away\)")
        run("idle-ok", "cleo", "--off", "--from", "lead")
        st = json.loads(run("status", "--json"))
        self.assertEqual(st["idle_ok"], {})
        self.assertIn("aem idle-ok", run("--help"))

        # Config limits validation for free_wait_minutes and free_again_minutes.
        cfg = eng.team()
        cfg["limits"]["free_wait_minutes"] = 7
        cfg["limits"]["free_again_minutes"] = 25
        eng.config("lead", json.dumps(cfg))
        self.assertEqual(loop.free_timings(eng.team()), (7 * 60, 25 * 60))

        cfg["limits"]["free_wait_minutes"] = 0
        self.no("limits.free_wait_minutes", eng.config, "lead", json.dumps(cfg))
        cfg["limits"]["free_wait_minutes"] = 5
        cfg["limits"]["free_again_minutes"] = -1
        self.no("limits.free_again_minutes", eng.config, "lead", json.dumps(cfg))

    def test_old_config_with_free_ok_loads_with_one_warning(self):
        cfg = eng.team()
        cfg["members"]["cleo"]["free_ok"] = True
        out = eng.config("lead", json.dumps(cfg))
        self.assertIn("WARNING: free_ok (cleo) is removed and has no effect", out)

        # CLI load emits exactly one warning on stderr and succeeds.
        r = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), "status"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr.count("WARNING: free_ok"), 1, r.stderr)


class IdleOkLoop(Loop):
    def hhmm_at(self, offset_sec):
        return time.strftime("%H:%M", time.localtime(self.now + offset_sec))

    def test_default_5_and_20_min_timings_and_config_override(self):
        # Under 1115, half the team free with nothing READY triggers at free_wait_minutes and repeats at free_again_minutes.
        self.assertEqual((loop.FREE_WAIT, loop.FREE_AGAIN), (300, 1200))
        self.now += loop.LEAD_QUIET + 10

        # 2 of 4 active members free with nothing READY: silent at 4 min, notifies at 5 min.
        self.set("cleo", "idle", 240)
        self.set("dora", "idle", 240)
        self.assertEqual(self.round(), [])
        got1 = self.round(60)
        self.assertEqual(len(got1), 1, got1)
        self.assertIn("cleo free 5 min", got1[0][3])

        # Silent at +15 min, notifies again at +20 min.
        self.assertEqual(self.round(900), [])
        got2 = self.round(300)
        self.assertEqual(len(got2), 1, got2)
        self.assertIn("cleo free 25 min", got2[0][3])

        # Project config overrides both numbers.
        self.set("cleo", "busy", 0, wrote=self.now)
        self.set("dora", "busy", 0, wrote=self.now)
        self.round(60)
        cfg = eng.team()
        cfg["limits"]["free_wait_minutes"] = 8
        cfg["limits"]["free_again_minutes"] = 30
        eng.config("lead", json.dumps(cfg))
        self.now += loop.LEAD_QUIET + 10
        self.set("cleo", "idle", 6 * 60)
        self.set("dora", "idle", 6 * 60)
        self.assertEqual(self.round(), [])                                      # 6 min < 8 min
        got3 = self.round(120)                                                  # 8 min -> notify
        self.assertEqual(len(got3), 1, got3)
        self.assertIn("dora", got3[0][3])
        self.assertEqual(self.round(25 * 60), [])                               # 25 min < 30 min
        got4 = self.round(5 * 60)                                               # 30 min -> repeat
        self.assertEqual(len(got4), 1, got4)
        self.assertIn("dora", got4[0][3])

    def test_free_ok_has_no_effect_and_logs_one_warning(self):
        cfg = eng.team()
        cfg["members"]["cleo"]["free_ok"] = True
        eng.config("lead", json.dumps(cfg))
        self.add(level="high", only=["ada"], priority=3)
        self.now += loop.LEAD_QUIET + 10
        self.set("cleo", "idle", loop.LATER)
        got = self.round()
        self.assertEqual(len(got), 1, got)
        self.assertIn("cleo", got[0][3])
        self.round(60)
        self.assertEqual(self.log().count("WARNING: free_ok (cleo) is removed"), 1)

    def test_all_free_members_in_one_notice_with_up_to_5_actionable_tasks(self):
        # Create held + later + 5 actionable low tasks (first is P1 so lacks-decision triggers detailed give work)
        # + 1 high-only task + 1 running task.
        held_t = self.add("held low job", level="low", priority=1, hold="owner check")
        waits_t = self.add("waits low job", level="low", priority=1, only=["ada"])
        self.gets("ada", waits_t); eng.report("ada", waits_t, "QUESTION", "which format?")
        self.round()                                                            # flush the QUESTION
        busy_ada = self.add("ada long", level="high", only=["ada"], minutes=60)
        self.gets("ada", busy_ada); self.set("ada", "busy", 0, wrote=self.now)
        only_tasks = [self.add(f"only job {i}", level="low", priority=1 if i == 0 else 2, only=["ada"]) for i in range(5)]
        high_only = self.add("high only job", level="high", priority=1, only=["ada"])
        running_t = self.add("running job", level="low", priority=1, only=["dora"])
        self.gets("dora", running_t)
        later_t = self.add("waits dep job", level="low", priority=1, only=["ada"], after=[running_t])
        self.now += loop.LEAD_QUIET + 10

        # ben free 7 min, cleo free 2 min -> P1 only_tasks[0] triggers ONE notice with both and up to 5 actionable tasks!
        self.set("ben", "idle", 7 * 60)
        self.set("cleo", "idle", 2 * 60)
        got = self.round()
        self.assertEqual(len(got), 1, got)
        text = got[0][3]
        self.assertIn("ben free 7 min", text)
        self.assertIn("cleo free 2 min", text)
        # Held and dep-blocked tasks are NOT listed as actionable; counted in one short line instead.
        self.assertNotIn(f"task {held_t}", text)
        self.assertNotIn(f"task {later_t}", text)
        self.assertIn("1 on hold, 1 later", text)
        self.assertIn(f"task {waits_t}", text); self.assertIn("WAITS: which format?", text)
        self.assertIn(f"task {only_tasks[0]}", text); self.assertIn("only ada", text)
        # Capped at 5 actionable tasks: 1 WAITS + first 4 only_tasks = 5; 5th only_task omitted.
        self.assertIn(f"task {only_tasks[3]}", text)
        self.assertNotIn(f"task {only_tasks[4]}", text)
        self.assertNotIn(f"task {high_only}", text)                             # neither ben nor cleo has level high
        self.assertNotIn(f"task {running_t}", text)                             # running task is not listed

        # 4 minutes later cleo is past 5 min, but was already named with ben -> no second notice.
        self.assertEqual(self.round(4 * 60), [])

    def test_out_and_machine_run_members_are_not_free(self):
        eng.out("lead", "cleo", "away")
        side = self.add("machine watch", side=True, machines=["bench"], only=["ben"])
        self.gets("ben", side)
        self.now += loop.LEAD_QUIET + 10
        self.set("cleo", "idle", 20 * 60)
        self.set("ben", "idle", 20 * 60)
        self.assertEqual(self.round(), [])

    def test_idle_ok_silences_until_end_then_tells_with_whole_idle_time(self):
        self.add(level="high", only=["ada"], priority=3)
        self.now += loop.LEAD_QUIET + 10

        # cleo has been idle for 10 min already; lead marks idle-ok for 20 min.
        self.set("cleo", "idle", 10 * 60)
        until = self.hhmm_at(20 * 60)
        eng.idle_ok("lead", "cleo", until, "waiting for upstream")

        # Silent while active (idle-ok line alone never causes a notice).
        self.assertEqual(self.round(), [])
        self.assertEqual(self.round(10 * 60), [])

        # Simulate status running right at expiry before the next loop round.
        self.now += 10 * 60 + 5
        st = eng.status()
        self.assertNotIn("cleo", st["idle_ok"])

        # Next round: cleo has been free 31 min (>= LATER), so summary tells with whole idle time (~31 min).
        got = self.round(60)
        self.assertEqual(len(got), 1, got)
        self.assertIn("give work:", got[0][3])
        self.assertIn("cleo (31 min", got[0][3])

    def test_every_notice_lists_idle_ok_and_out_on_same_line_without_triggering(self):
        until = self.hhmm_at(30 * 60)
        eng.idle_ok("lead", "cleo", until, "waiting for build")
        eng.out("lead", "ben", "on break")
        self.set("cleo", "idle", 10 * 60)
        self.set("ben", "idle", 10 * 60)
        self.now += loop.LEAD_QUIET + 10

        # Alone, idle-ok/out never triggers a notice.
        self.assertEqual(self.round(), [])

        # An unrelated QUESTION notice carries the idle-ok/out line with both cleo (since, until, why) and ben (out).
        a = self.add(only=["ada"]); self.gets("ada", a)
        eng.report("ada", a, "QUESTION", "ship now?")
        got = self.round(60)
        self.assertEqual(len(got), 1, got)
        self.assertRegex(
            got[0][3],
            rf"idle-ok/out: cleo idle-ok since \d\d:\d\d until {until} \(waiting for build\); ben out \(on break\)",
        )

    def test_ready_task_ends_idle_ok_and_idle_ok_hint_only_rides_along(self):
        until = self.hhmm_at(45 * 60)
        eng.idle_ok("lead", "cleo", until, "waiting")
        self.set("cleo", "idle", loop.REMIND + 60)

        # ada is busy on a long task (> 20 min remaining even after LATER)
        busy_ada = self.add("ada long work", level="high", only=["ada"], minutes=60)
        self.gets("ada", busy_ada)
        self.set("ada", "busy", 0, wrote=self.now)

        # High-level --only task cannot be done by cleo (low only) -> no alert.
        self.add("high only", level="high", only=["ada"])
        self.assertEqual(self.round(), [])

        # Low-level --only task and held task NEVER send a notice by themselves (not NOW, not after LATER).
        t_only = self.add("low only", level="low", only=["ada"])
        t_held = self.add("low held", level="low", hold="review")
        self.assertEqual(self.round(60), [])
        self.assertEqual(self.round(loop.LATER), [])

        # When an unrelated notice goes out anyway, t_only rides along and held task is excluded.
        q = self.add("q", only=["ben"]); self.gets("ben", q)
        eng.report("ben", q, "QUESTION", "ship now?")
        got = self.round(60)
        self.assertEqual(len(got), 1, got)
        self.assertIn(f"idle-ok cleo could do task {t_only}", got[0][3])
        self.assertNotIn(f"task {t_held}", got[0][3])

        # Fitting READY task goes to cleo as always and ends the idle-ok mark.
        t_ready = self.add("for cleo", level="low")
        got3 = self.round(60)
        self.assertIn(("ACT", "cleo", t_ready), [n[:3] for n in got3], got3)
        self.gets("cleo", t_ready)
        self.assertNotIn("cleo", eng.status()["idle_ok"])

    def test_staggered_free_members_consolidate_and_refresh_timer(self):
        # Nothing READY: ben (0 READY < 1 free) wakes at 5m; cleo joins 10m later -> consolidated notice & refreshes timers.
        self.now += loop.LEAD_QUIET + 10

        self.set("ben", "idle", 5 * 60)
        got1 = self.round()
        self.assertEqual(len(got1), 1, got1)
        self.assertIn("ben free 5 min", got1[0][3])
        self.now += 10 * 60
        self.set("cleo", "idle", 5 * 60)
        got2 = self.round()
        self.assertEqual(len(got2), 1, got2)
        self.assertIn("ben free 15 min", got2[0][3])
        self.assertIn("cleo free 5 min", got2[0][3])

        # t=25m: 10 min after the consolidated notice -> quiet!
        self.assertEqual(self.round(10 * 60), [])

        # t=35m: 20 min after the consolidated notice -> ONE notice with both again.
        got3 = self.round(10 * 60)
        self.assertEqual(len(got3), 1, got3)
        self.assertIn("ben free 35 min", got3[0][3])
        self.assertIn("cleo free 25 min", got3[0][3])

    def test_actionable_tasks_skips_never_and_both_look_directions(self):
        # Forward look conflict: cleo worked on w1, so look task l1 looks at cleo's own work.
        w1 = self.add("cleo work", level="low", only=["cleo"], needs_look=True, look_by=["dora"])
        self.gets("cleo", w1); self.done("cleo", w1)
        l1 = w1 + 1

        # Reverse look conflict: cleo looked at w2 (via l2), then w2 is reopened as --only ada.
        w2 = self.add("ada work", level="low", only=["ada"], needs_look=True, look_by=["cleo"])
        self.gets("ada", w2); self.done("ada", w2)
        l2 = w2 + 1
        self.gets("cleo", l2); self.done("cleo", l2, "NOGO", "needs rework")
        self.edit(w2, state="READY", only=["ada"])

        # Explicit --never (direct member and group) tasks.
        t_never_direct = self.add("for ada never cleo", level="low", only=["ada"], never=["cleo"])
        cleo_group = eng.team()["members"]["cleo"]["group"]
        t_never_group = self.add("for ada never group", level="low", only=["ada"], never=[cleo_group])
        self.round()                                                            # collect prior DONE/NOGO notices
        self.now += loop.LEAD_QUIET + 10
        self.round(loop.LATER)                                                  # flush batch so it starts empty

        # Mark cleo idle-ok while ada is busy > 20 min: none of the 4 forbidden tasks rides along.
        busy_ada = self.add("ada long", level="high", only=["ada"], minutes=40)
        eng.next_task("ada", busy_ada)
        self.set("ada", "busy", 0, wrote=self.now)
        until = self.hhmm_at(30 * 60)
        eng.idle_ok("lead", "cleo", until, "waiting")
        self.set("cleo", "idle", 10 * 60)
        self.assertEqual(self.round(60), [])

        # Control: t_ok does not wake the lead alone, but rides along in the next notice while forbidden tasks stay omitted.
        t_ok = self.add("for ada ok for cleo", level="low", priority=1, only=["ada"])
        self.assertEqual(self.round(60), [])
        q = self.add("q", only=["ben"]); self.gets("ben", q)
        eng.report("ben", q, "QUESTION", "need answer?")
        got_ok = self.round(60)
        self.assertEqual(len(got_ok), 1, got_ok)
        self.assertIn(f"idle-ok cleo could do task {t_ok}", got_ok[0][3])
        for bad in (l1, w2, t_never_direct, t_never_group):
            self.assertNotIn(f"task {bad}", got_ok[0][3])

        # Also omitted from give work: when cleo is free (after idle-ok --off; P1 t_ok triggers lacks-decision).
        eng.idle_ok("lead", "cleo", off=True)
        self.now += loop.LEAD_QUIET + 10
        got_free = self.round(60)
        self.assertEqual(len(got_free), 1, got_free)
        self.assertIn(f"task {t_ok}", got_free[0][3])
        for bad in (l1, w2, t_never_direct, t_never_group):
            self.assertNotIn(f"task {bad}", got_free[0][3])


if __name__ == "__main__":
    unittest.main()
