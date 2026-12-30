"""1054: busy machine notice dedup (check+machine, 60-min know repeat, 10-min free reset),
lead hold-machine command, and at most 3 tasks named in busy notice."""
import json, os, subprocess, sys, time, unittest

from test_eng import ROOT, Case, eng
from test_loop import Loop
from test_checks import CONTROL_SCRIPT
import loop

MIN = 60


class HoldMachineCommand(Case):
    def hhmm(self, offset_sec):
        return time.strftime("%H:%M", time.localtime(time.time() + offset_sec))

    def test_hold_machine_validation_and_off(self):
        self.assertEqual(eng.VERSION, 7)
        until = self.hhmm(90 * MIN)

        self.no("only lead", eng.hold_machine, "ada", "bench", until, "maintenance")
        self.no("unknown machine", eng.hold_machine, "lead", "no-such-box", until, "maintenance")
        self.no("needs", eng.hold_machine, "lead", "bench", None, "maintenance")
        self.no("reason", eng.hold_machine, "lead", "bench", until, "")
        self.no("reason", eng.hold_machine, "lead", "bench", until, "   ")
        self.no("reason", eng.hold_machine, "lead", "bench", until, "x" * 301)
        self.no("not a time", eng.hold_machine, "lead", "bench", "later", "maintenance")
        self.no("either --off", eng.hold_machine, "lead", "bench", until, "maintenance", off=True)

        # Refused if a task already holds the machine.
        t = self.add("uses bench", machines=["bench"], only=["ada"])
        self.gets("ada", t)
        self.no(f"bench belongs to task {t}", eng.hold_machine, "lead", "bench", until, "maintenance")
        self.done("ada", t)

        # Lead holds bench (no 45-min cap: 90 min works).
        shown = eng.hm(eng.clock(until))
        out = eng.hold_machine("lead", "bench", until, "external run")
        self.assertIn(f"bench is held until {shown}: external run", out)

        # status JSON and screen show it.
        st = eng.status()
        self.assertEqual(st["machines"]["bench"]["hold"], "external run")
        self.assertIsNotNone(st["machines"]["bench"]["until"])
        self.assertIsNone(st["machines"]["bench"]["task"])
        self.assertIn(f"held until {shown}: external run", eng.screen(st))

        # No task can start on it or take it while held.
        b = self.add("needs bench", machines=["bench"], only=["ben"])
        self.refused("ben", b, f"bench is held until {shown}: external run")
        plain = self.add("plain", only=["ada"])
        self.gets("ada", plain)
        self.no(f"bench is held until {shown}: external run", eng.take, "ada", "bench", plain, until)
        self.no("eng hold-machine bench --off", eng.free, "lead", "bench")

        # eng config cannot drop a held machine.
        cfg = eng.team()
        del cfg["machines"]["bench"]
        self.no("machines.bench: can't go", eng.config, "lead", json.dumps(cfg))

        # Updating an existing lead hold works.
        until2 = self.hhmm(120 * MIN)
        shown2 = eng.hm(eng.clock(until2))
        out2 = eng.hold_machine("lead", "bench", until2, "extended run")
        self.assertIn(f"bench is held until {shown2}: extended run", out2)
        self.assertEqual(eng.status()["machines"]["bench"]["hold"], "extended run")

        # --off releases it cleanly; tasks can now get it.
        off_out = eng.hold_machine("lead", "bench", off=True)
        self.assertIn("bench is no longer held", off_out)
        self.assertIsNone(eng.status()["machines"]["bench"]["hold"])
        self.gets("ben", b)

    def test_hold_machine_cli_both_arg_orders_and_help(self):
        def run(*a, ok=True):
            r = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), *a],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode == 0, ok, r.stderr)
            return r.stdout + r.stderr

        until = self.hhmm(40 * MIN)
        shown = eng.hm(eng.clock(until))
        out1 = run("hold-machine", "bench", "full suite", "--until", until, "--from", "lead")
        self.assertIn(f"bench is held until {shown}: full suite", out1)
        scr = run("status")
        self.assertIn(f"held until {shown}: full suite", scr)

        out2 = run("hold-machine", "bench", "--off", "--from", "lead")
        self.assertIn("bench is no longer held", out2)
        st = json.loads(run("status", "--json"))
        self.assertIsNone(st["machines"]["bench"]["hold"])

        # Intermixed order: --until before WHY also works.
        out3 = run("hold-machine", "vm-1", "--until", until, "driver test", "--from", "lead")
        self.assertIn(f"vm-1 is held until {shown}: driver test", out3)
        run("hold-machine", "vm-1", "--off", "--from", "lead")

        self.assertIn("eng hold-machine", run("--help"))


class BusyNoticeAndHoldLoop(Loop):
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

    # --- Requirement 1 (updated in 1115): busy machine is summary (LATER) once per machine per busy episode; free 10 min = new
    def test_1_dedup_by_check_and_machine_even_when_reason_and_tasks_change(self):
        ctrl, _ = self.make_check("machines", {"mode": "ok", "out": {"busy": {"bench": "ssh session"}}})
        t1 = self.add("job 1", only=["ada"])
        self.gets("ada", t1)
        self.set("ada", "busy", 0, wrote=self.now)

        # First time busy: queued as LATER (not immediate NOW), flushed under know: on 30-min summary.
        self.assertEqual(self.round(), [])
        with eng.data() as db:
            batch = loop.value(db, "batch") or []
        busy_items = [b for b in batch if b["key"].startswith("check-busy ")]
        self.assertEqual(len(busy_items), 1, batch)
        self.assertEqual(busy_items[0]["mark"], "LATER")

        # Reason changes AND running task list changes -> NO duplicate notice!
        t2 = self.add("job 2", only=["ben"])
        self.gets("ben", t2)
        self.set("ben", "busy", 0, wrote=self.now)
        self.set_ctrl(ctrl, {"mode": "ok", "out": {"busy": {"bench": "scp copy; ssh session"}}})
        self.assertEqual(self.round(5 * MIN), [])

        got_know = self.round(loop.LATER)
        self.assertEqual(len(got_know), 1, got_know)
        self.assertIn("know:", got_know[0][3])
        self.assertNotIn("decide:", got_know[0][3])
        self.assertIn("bench is busy (ssh session)", got_know[0][3])

        # Continues busy with changing reasons/tasks -> once per machine, never repeated while continuously busy!
        t3 = self.add("job 3", only=["cleo"])
        self.gets("cleo", t3)
        self.set("cleo", "busy", 0, wrote=self.now)
        self.set_ctrl(ctrl, {"mode": "ok", "out": {"busy": {"bench": "harness run"}}})
        self.assertEqual(self.round(15 * MIN), [])
        self.set_ctrl(ctrl, {"mode": "ok", "out": {"busy": {"bench": "another reason"}}})
        self.assertEqual(self.round(60 * MIN), [])
        self.assertEqual(self.round(loop.LATER), [])

    def test_1_free_under_10_min_is_same_episode_free_10_min_is_new(self):
        ctrl, _ = self.make_check("machines", {"mode": "ok", "out": {"busy": {"bench": "run 1"}}})
        t1 = self.add("job 1", only=["ada"])
        self.gets("ada", t1)
        self.set("ada", "busy", 0, wrote=self.now)

        # Initial busy -> flushed in 30-min summary.
        self.assertEqual(self.round(), [])
        got1 = self.round(loop.LATER)
        self.assertEqual(len(got1), 1, got1)
        self.assertIn("know:", got1[0][3])

        # Free for 9 minutes (< 10 min), then busy again with a different reason -> NOT new!
        self.set_ctrl(ctrl, {"mode": "ok", "out": {}})
        self.assertEqual(self.round(MIN), [])                                       # free_since = t+1m
        self.assertEqual(self.round(8 * MIN), [])                                   # free for 8m
        self.set_ctrl(ctrl, {"mode": "ok", "out": {"busy": {"bench": "run 2"}}})
        self.assertEqual(self.round(MIN), [])                                       # free for 9m < 10m -> same episode
        self.assertEqual(self.round(loop.LATER), [])

        # Now free for 10 full minutes (>= 10 min), then busy again -> NEW summary item!
        self.set_ctrl(ctrl, {"mode": "ok", "out": {}})
        self.assertEqual(self.round(MIN), [])                                       # free_since set
        self.assertEqual(self.round(10 * MIN), [])                                  # free for 10m -> reset
        self.set_ctrl(ctrl, {"mode": "ok", "out": {"busy": {"bench": "run 3"}}})
        self.assertEqual(self.round(MIN), [])
        got2 = self.round(loop.LATER)
        self.assertEqual(len(got2), 1, got2)
        self.assertIn("know:", got2[0][3])
        self.assertIn("bench is busy (run 3)", got2[0][3])

    def test_1_different_check_or_machine_tracked_independently(self):
        ctrl1, _ = self.make_check("chk-a", {"mode": "ok", "out": {"busy": {"bench": "job a"}}})
        ctrl2, _ = self.make_check("chk-b", {"mode": "ok", "out": {}})
        t1 = self.add("job 1", only=["ada"])
        self.gets("ada", t1)
        self.set("ada", "busy", 0, wrote=self.now)

        self.assertEqual(self.round(), [])
        got1 = self.round(loop.LATER)
        self.assertEqual(len(got1), 1, got1)
        self.assertIn("check chk-a: bench is busy", got1[0][3])

        # Second machine on same check -> new summary item.
        self.set_ctrl(ctrl1, {"mode": "ok", "out": {"busy": {"bench": "job a", "vm-1": "vm job"}}})
        self.assertEqual(self.round(MIN), [])
        got2 = self.round(loop.LATER)
        self.assertEqual(len(got2), 1, got2)
        self.assertIn("vm-1 is busy", got2[0][3])
        self.assertNotIn("bench is busy", got2[0][3])

        # Same machine on a different check -> new summary item.
        self.set_ctrl(ctrl2, {"mode": "ok", "out": {"busy": {"bench": "other check"}}})
        self.assertEqual(self.round(MIN), [])
        got3 = self.round(loop.LATER)
        self.assertEqual(len(got3), 1, got3)
        self.assertIn("check chk-b: bench is busy", got3[0][3])

    def test_1_busy_without_unheld_tasks_then_tasks_start_stop_and_restart(self):
        ctrl, _ = self.make_check("machines", {"mode": "ok", "out": {"busy": {"bench": "external"}}})
        # Busy with no running unheld tasks -> silent.
        self.assertEqual(self.round(), [])
        self.assertEqual(self.round(loop.LATER), [])
        # First unheld task starts while busy -> queued for summary.
        t1 = self.add("job 1", only=["ada"])
        self.gets("ada", t1)
        self.set("ada", "busy", 0, wrote=self.now)
        self.assertEqual(self.round(MIN), [])
        got1 = self.round(loop.LATER)
        self.assertEqual(len(got1), 1, got1)
        self.assertIn("know:", got1[0][3])
        # Unheld tasks stop for 15 min while machine stays continuously busy -> NOT a free break.
        self.done("ada", t1)
        self.set("ada", "busy", 0, wrote=self.now)
        self.assertEqual(self.round(15 * MIN), [])
        self.round(loop.LATER)                                                      # flush DONE
        # New unheld task starts -> same episode, no new busy notice.
        t2 = self.add("job 2", only=["ben"])
        self.gets("ben", t2)
        self.set("ben", "busy", 0, wrote=self.now)
        self.assertEqual(self.round(MIN), [])
        self.assertEqual(self.round(loop.LATER), [])

    def test_2_hold_expires_while_still_busy_emits_both_busy_and_hold_ended_in_summary(self):
        self.make_check("machines", {"mode": "ok", "out": {"busy": {"bench": "overran"}}})
        t1 = self.add("job 1", only=["ada"])
        self.gets("ada", t1)
        self.set("ada", "busy", 0, wrote=self.now)
        until = self.hhmm_at(20 * MIN)
        eng.hold_machine("lead", "bench", until, "short job")
        self.assertEqual(self.round(), [])
        self.assertEqual(self.round(21 * MIN), [])
        got = self.round(loop.LATER)
        self.assertEqual(len(got), 1, got)
        self.assertIn("know:", got[0][3])
        self.assertIn("bench is busy (overran)", got[0][3])
        self.assertIn("hold on bench ended", got[0][3])

    # --- Requirement 2: hold-machine suppresses notices, blocks tasks, auto-frees with one know line
    def test_2_hold_machine_suppresses_notices_and_auto_frees_with_know_line(self):
        ctrl, dump = self.make_check("machines", {
            "mode": "ok",
            "out": {
                "busy": {"bench": "full run"},
                "tell": [{"key": "bench", "text": "bench active outside eng", "now": True}],
            },
        })
        t1 = self.add("plain job", only=["ada"])
        self.gets("ada", t1)
        self.set("ada", "busy", 0, wrote=self.now)
        need_bench = self.add("needs bench", machines=["bench"], only=["ben"])

        until = self.hhmm_at(30 * MIN)
        shown = eng.hm(eng.clock(until))
        eng.hold_machine("lead", "bench", until, "full suite")

        # While held: no task gets bench, no busy or tell notice comes, check sees held_by_task set.
        self.assertEqual(self.round(), [])
        self.assertEqual(self.round(10 * MIN), [])
        self.refused("ben", need_bench, f"bench is held until {shown}: full suite")
        with open(dump) as f:
            payload = json.load(f)
        by_res = {r["name"]: r for r in payload["resources"]}
        self.assertIsNotNone(by_res["bench"]["held_by_task"])
        self.assertEqual(by_res["bench"]["member"], "lead")
        self.assertIn(f"held until {shown}: full suite (busy: full run)", eng.screen(eng.status()))

        # Clear busy before hold ends so expiry produces only the hold-ended know line.
        self.set_ctrl(ctrl, {"mode": "ok", "out": {}})
        self.assertEqual(self.round(10 * MIN), [])                                  # t+20m: still held

        # Advance past end time (t+31m): hold frees itself BEFORE round so status and task handout work immediately.
        self.now += 11 * MIN
        self.assertIsNone(eng.status()["machines"]["bench"]["hold"])
        self.gets("ben", need_bench)
        self.set("ben", "busy", 0, wrote=self.now)

        # Next round queues ONE LATER ("know") line for the ended hold, NOT NOW.
        self.assertEqual(self.round(), [])
        with eng.data() as db:
            batch = loop.value(db, "batch") or []
        hold_items = [b for b in batch if b["key"].startswith("hold-ended ")]
        self.assertEqual(len(hold_items), 1, batch)
        self.assertEqual(hold_items[0]["mark"], "LATER")
        self.assertIn("hold on bench ended", hold_items[0]["text"])
        self.assertIn("full suite", hold_items[0]["text"])

        # Flushes under know: once, never repeated.
        got = self.round(loop.LATER)
        self.assertEqual(len(got), 1, got)
        self.assertIn("know:", got[0][3])
        self.assertNotIn("decide:", got[0][3])
        self.assertIn("hold on bench ended", got[0][3])
        self.assertEqual(self.round(loop.LATER), [])

    def test_2_hold_machine_off_does_not_emit_know_line(self):
        until = self.hhmm_at(30 * MIN)
        eng.hold_machine("lead", "bench", until, "quick check")
        self.round()
        eng.hold_machine("lead", "bench", off=True)
        self.assertEqual(self.round(MIN), [])
        self.assertEqual(self.round(loop.LATER), [])

    def test_2_hold_machine_drops_pending_busy_notice_in_batch(self):
        ctrl, _ = self.make_check("machines", {"mode": "ok", "out": {"busy": {"bench": "long job"}}})
        t1 = self.add("job 1", only=["ada"])
        self.gets("ada", t1)
        self.set("ada", "busy", 0, wrote=self.now)
        self.assertEqual(self.round(), [])                                          # queues LATER in batch
        with eng.data() as db:
            self.assertTrue(any(b["key"].startswith("check-busy ") for b in (loop.value(db, "batch") or [])))

        # Lead holds bench -> pending LATER busy notice is dropped from batch!
        eng.hold_machine("lead", "bench", self.hhmm_at(60 * MIN), "expected run")
        with eng.data() as db:
            self.assertFalse(any(b["key"].startswith("check-busy ") for b in (loop.value(db, "batch") or [])))
        self.assertEqual(self.round(loop.LATER), [])

    # --- Requirement 3: task list in busy notice names at most 3 tasks
    def test_3_task_list_names_at_most_3(self):
        cfg = eng.team()
        cfg["members"]["erin"] = {"name": "erin", "group": "blue", "levels": ["low"], "pane": "%5"}
        eng.config("lead", json.dumps(cfg))
        ctrl, _ = self.make_check("machines", {"mode": "ok", "out": {"busy": {"bench": "external run"}}})

        # 5 running unheld tasks: only first 3 named + "and 2 more".
        tasks = []
        for who in ("ada", "ben", "cleo", "dora", "erin"):
            t = self.add(f"work {who}", level="low", only=[who])
            self.gets(who, t)
            self.set(who, "busy", 0, wrote=self.now)
            tasks.append(t)

        self.assertEqual(self.round(), [])
        got = self.round(loop.LATER)
        self.assertEqual(len(got), 1, got)
        text = got[0][3]
        for t in tasks[:3]:
            self.assertIn(f"task {t} (", text)
        for t in tasks[3:]:
            self.assertNotIn(f"task {t} (", text)
        self.assertIn("and 2 more", text)

        # Free 10 min, finish 2 tasks so exactly 3 remain -> all 3 named, no "more".
        self.set_ctrl(ctrl, {"mode": "ok", "out": {}})
        self.assertEqual(self.round(MIN), [])
        self.assertEqual(self.round(10 * MIN), [])
        for who, t in zip(("dora", "erin"), tasks[3:]):
            self.done(who, t)
            self.set(who, "busy", 0, wrote=self.now)
        self.round(loop.LATER)                                                      # flush DONEs
        self.set_ctrl(ctrl, {"mode": "ok", "out": {"busy": {"bench": "external run 2"}}})
        self.assertEqual(self.round(MIN), [])
        got2 = self.round(loop.LATER)
        self.assertEqual(len(got2), 1, got2)
        text2 = got2[0][3]
        for t in tasks[:3]:
            self.assertIn(f"task {t} (", text2)
        self.assertNotIn("more", text2)


if __name__ == "__main__":
    unittest.main()
