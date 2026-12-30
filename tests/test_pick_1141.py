"""1141: first members get ordinary work while free, takes_first gets hard work first, no restrictions."""
import json, os, time, unittest

from test_eng import ROOT, Case, eng
from test_loop import Loop, MIN
import loop


def with_pick(cfg, *, takes_first=True, first=True, extra=None):
    """Returns a copy of cfg with pick preferences applied."""
    cfg = json.loads(json.dumps(cfg))
    for m in cfg["members"].values():
        m.pop("first", None)
        m.pop("takes_first", None)
    if takes_first and "ada" in cfg["members"]:
        cfg["members"]["ada"]["takes_first"] = ["high"]
    if first and "dora" in cfg["members"]:
        cfg["members"]["dora"]["first"] = True
    if extra:
        for k, v in extra.items():
            cfg["members"][k] = v
    return cfg


class PickCase(Case):
    def setUp(self):
        super().setUp()
        self.apply_pick()

    def apply_pick(self, **kw):
        cfg = with_pick(eng.team(), **kw)
        eng.config("lead", json.dumps(cfg))

    def set_states(self, states):
        with eng.data() as db:
            loop.value(db, "states", states)


class ConfigTakesFirst(PickCase):
    def test_takes_first_validation_and_example_file(self):
        with open(os.path.join(ROOT, "team.example.json"), encoding="utf-8") as f:
            ex = json.load(f)
        self.assertEqual(eng.faults(ex), [])
        self.assertIn("takes_first", ex["members"]["m1"])
        self.assertEqual(ex["members"]["m1"]["takes_first"], ["high"])
        self.assertTrue(ex["members"]["m4"].get("first"))

        good = eng.team()
        for place, mutate in (
            ("members.ada.takes_first", lambda c: c["members"]["ada"].update(takes_first="high")),
            ("members.ada.takes_first[0]", lambda c: c["members"]["ada"].update(takes_first=["bogus"])),
            ("members.ben.takes_first[0]", lambda c: c["members"]["ben"].update(takes_first=["high"])),
        ):
            with self.subTest(place):
                bad = json.loads(json.dumps(good))
                mutate(bad)
                self.no(place.replace(".", r"\.").replace("[", r"\[").replace("]", r"\]"), eng.config, "lead", json.dumps(bad))


class Rule1And2FirstMember(PickCase):
    def test_rule1_ordinary_task_goes_to_free_first_member(self):
        a = self.add("easy job", level="low")
        self.refused("ada", a, "left for dora (first)")
        self.refused("ben", a, "left for dora (first)")
        self.refused("cleo", a, "left for dora (first)")
        self.gets("dora", a)

    def test_rule1_multiple_first_members_wait_until_all_busy(self):
        self.apply_pick(extra={
            "eve": {"name": "eve", "group": "blue", "levels": ["low", "medium"], "pane": "%5", "first": True},
        })
        t1, t2, t3 = self.add("one"), self.add("two"), self.add("three")
        self.refused("ada", t1, "left for dora, eve (first)")
        self.gets("dora", t1)
        # eve is still free, so ada still leaves t2 to eve.
        self.refused("ada", t2, "left for eve (first)")
        self.gets("eve", t2)
        # Now no first member is free -> ada takes t3 at once.
        self.gets("ada", t3)

    def test_rule1_side_task_does_not_make_first_member_busy_for_ordinary(self):
        s = self.add("watch", side=True)
        self.gets("dora", s)
        a = self.add("ordinary", level="low")
        # dora only has a side task, so dora is still free for ordinary work.
        self.refused("ada", a, "left for dora (first)")
        self.gets("dora", a)

    def test_rule2_when_first_running_other_takes_at_once(self):
        busy = self.add("dora work", only=["dora"])
        self.gets("dora", busy)
        a = self.add("ordinary", level="low")
        self.gets("ada", a)

    def test_rule2_when_first_out_other_takes_at_once(self):
        eng.out("lead", "dora", "quota empty")
        a = self.add("ordinary", level="low")
        self.gets("ada", a)

    def test_rule2_when_first_no_quota_other_takes_at_once(self):
        now = time.time()
        self.set_states({
            "ada": {"state": "idle", "since": now - 60, "used": 0, "quota": None},
            "dora": {"state": "idle", "since": now - 60, "used": 0, "quota": 0.5},
        })
        a = self.add("ordinary", level="low")
        self.gets("ada", a)

    def test_rule2_when_first_busy_waiting_gone_or_offline_in_states(self):
        now = time.time()
        for label, dora_state in (
            ("busy", {"state": "busy", "since": now, "used": 0, "quota": 50.0}),
            ("waiting", {"state": "waiting", "since": now, "used": 0, "quota": 50.0}),
            ("gone", {"state": "gone", "since": now, "used": 0, "quota": 50.0}),
            ("offline", None),
        ):
            with self.subTest(label):
                st = {"ada": {"state": "idle", "since": now - 60, "used": 0}}
                if dora_state is not None:
                    st["dora"] = dora_state
                self.set_states(st)
                t = self.add(f"job {label}", level="low")
                self.gets("ada", t)
                self.done("ada", t)

    def test_rule2_when_external_first_in_shell_other_takes_at_once(self):
        cfg = eng.team()
        cfg["members"]["dora"]["state"] = ["true"]
        eng.config("lead", json.dumps(cfg))
        now = time.time()
        self.set_states({
            "ada": {"state": "idle", "since": now - 60, "used": 0},
            "dora": {"state": "shell", "since": now - 60, "used": 0, "quota": 50.0},
        })
        a = self.add("ordinary", level="low")
        self.gets("ada", a)

    def test_rule2_when_first_held_stopped_red_waits_send_or_reserved(self):
        # 1) Stopped (hold <> '')
        h = self.add("held task", only=["dora"])
        self.gets("dora", h)
        self.edit(h, hold="wait for owner")
        a = self.add("ordinary 1", level="low")
        self.gets("ada", a)
        self.done("ada", a)
        self.edit(h, state="DROPPED")

        # 2) Non-look RED
        r = self.add("red task", only=["dora"])
        self.gets("dora", r)
        self.done("dora", r, "RED")
        b = self.add("ordinary 2", level="low")
        self.gets("ada", b)
        self.done("ada", b)
        self.edit(r, state="DROPPED")

        # 3) WAITS with send command (loop will not send NEXT while WAITS)
        cfg = eng.team()
        cfg["members"]["dora"]["send"] = ["true"]
        eng.config("lead", json.dumps(cfg))
        q = self.add("question task", only=["dora"])
        self.gets("dora", q)
        eng.report("dora", q, "QUESTION", "which way?")
        c = self.add("ordinary 3", level="low")
        self.gets("ada", c)
        self.done("ada", c)
        self.edit(q, state="DROPPED")

        # 4) Reserved for a timed task
        timed = self.add("timed task", only=["dora"], not_before="23:59")
        with eng.data() as db:
            loop.value(db, "reservations", {str(timed): {"member": "dora", "not_before": time.time() + 180, "at": time.time()}})
        d = self.add("ordinary 4", level="low")
        self.gets("ada", d)

    def test_rule2_when_first_cannot_do_task_other_takes_at_once(self):
        # dora looks at own work -> misfit for dora -> ada takes look even while dora is free.
        w = self.add("dora work", only=["dora"], needs_look=True)
        self.gets("dora", w)
        self.done("dora", w)
        look_id = w + 1
        self.gets("ada", look_id)


class Rule3TakesFirst(PickCase):
    def test_rule3_hard_task_goes_to_takes_first_even_when_first_is_free(self):
        h = self.add("hard job", level="high")
        self.refused("dora", h, "left for ada (takes high first)")
        self.gets("ada", h)

    def test_rule3_when_takes_first_busy_first_member_takes_it(self):
        busy = self.add("ada work", only=["ada"])
        self.gets("ada", busy)
        h = self.add("hard job", level="high")
        self.gets("dora", h)

    def test_rule3_when_takes_first_out_first_member_takes_it(self):
        eng.out("lead", "ada", "paused")
        h = self.add("hard job", level="high")
        self.gets("dora", h)

    def test_rule3_when_takes_first_held_or_no_quota_first_takes_it(self):
        now = time.time()
        self.set_states({
            "ada": {"state": "idle", "since": now - 60, "used": 0, "quota": 0.0},
            "dora": {"state": "idle", "since": now - 60, "used": 0, "quota": 90.0},
        })
        h = self.add("hard job", level="high")
        self.gets("dora", h)

    def test_rule3_fallback_order_when_takes_first_busy(self):
        self.apply_pick(extra={
            "eve": {"name": "eve", "group": "red", "levels": ["low", "medium", "high"], "pane": "%5"},
        })
        busy_ada = self.add("ada work", only=["ada"])
        self.gets("ada", busy_ada)
        h = self.add("hard job", level="high")
        # ada is busy, dora is first and free -> eve leaves h for dora; when dora is also busy, eve takes it.
        self.refused("eve", h, "left for dora (first)")
        busy_dora = self.add("dora work", only=["dora"])
        eng.next_task("dora", busy_dora)
        self.gets("eve", h)

    def test_rule3_only_overrides_takes_first(self):
        h = self.add("dora hard", level="high", only=["dora"])
        self.gets("dora", h)


class Rule4HardBeforeEasy(PickCase):
    def test_rule4_takes_first_member_gets_hard_before_higher_priority_easy(self):
        eng.out("lead", "dora", "busy elsewhere")
        easy = self.add("urgent easy", priority=1, level="low")
        hard = self.add("complex work", priority=2, level="high")
        self.gets("ada", hard)
        self.assertEqual(self.task(easy)["state"], "READY")

    def test_rule4_other_capable_member_gets_hard_before_easy_when_takes_first_busy(self):
        eng.out("lead", "ada", "away")
        easy = self.add("urgent easy", priority=1, level="low")
        hard = self.add("complex work", priority=2, level="high")
        self.gets("dora", hard)
        self.assertEqual(self.task(easy)["state"], "READY")

    def test_rule4_only_easy_does_not_beat_ready_hard_for_same_member(self):
        easy = self.add("ada easy", priority=1, level="low", only=["ada"])
        hard = self.add("complex work", priority=2, level="high")
        self.gets("ada", hard)
        self.assertEqual(self.task(easy)["state"], "READY")

    def test_rule4_blocked_hard_task_does_not_starve_easy_task(self):
        eng.out("lead", "dora", "away")
        dep = self.add("dep", only=["ben"])
        hard = self.add("blocked hard", priority=1, level="high", after=[dep])
        easy = self.add("ready easy", priority=2, level="low")
        self.gets("ada", easy)
        self.assertEqual(self.task(hard)["state"], "READY")

    def test_rule4_returned_task_still_comes_first(self):
        eng.out("lead", "dora", "away")
        easy = self.add("answered easy", level="low")
        self.gets("ada", easy)
        eng.report("ada", easy, "QUESTION", "which?")
        # Keep ada busy so answer doesn't auto-start, then free ada with hard READY too.
        other = self.add("other", only=["ada"])
        self.gets("ada", other)
        eng.answer("lead", easy, "option A")
        hard = self.add("complex work", level="high")
        out = self.done("ada", other)
        self.assertIn(f"Task {easy} ", out)
        self.assertEqual(self.task(hard)["state"], "READY")


class Rule5NextAndStatusReasons(PickCase):
    def test_rule5_next_and_status_show_one_line_reason_for_first_and_takes_first(self):
        now = time.time()
        self.set_states({
            "ada": {"state": "idle", "since": now - 120, "used": 0},
            "dora": {"state": "idle", "since": now - 120, "used": 0, "quota": 80.0},
        })
        easy = self.add("easy job", level="low")
        nxt_ada = eng.next_task("ada")
        self.assertIn("NO TASK FITS", nxt_ada)
        self.assertIn(f"  {easy}: left for dora (first)", nxt_ada)

        scr1 = eng.screen(eng.status())
        self.assertIn("no task fits: left for dora (first)", scr1)
        self.assertIn("(left for dora (first))", scr1)

        # Now add a high task and drop easy: dora sees why high was not given to dora.
        self.edit(easy, state="DROPPED")
        hard = self.add("hard job", level="high")
        nxt_dora = eng.next_task("dora")
        self.assertIn("NO TASK FITS", nxt_dora)
        self.assertIn(f"  {hard}: left for ada (takes high first)", nxt_dora)

        scr2 = eng.screen(eng.status())
        self.assertIn("no task fits: left for ada (takes high first)", scr2)
        self.assertIn("(left for ada (takes high first))", scr2)

        # Once ada is out, the hold reason disappears and dora fits hard.
        eng.out("lead", "ada", "away")
        scr3 = eng.screen(eng.status())
        self.assertNotIn("left for ada", scr3)
        self.assertIn(f"task {hard} fits", scr3)


class LoopPickIntegration(Loop):
    def setUp(self):
        super().setUp()
        eng.config("lead", json.dumps(with_pick(eng.team())))

    def test_loop_routes_ordinary_to_first_and_hard_to_takes_first(self):
        self.set("ada", "idle", 5 * MIN)
        self.set("dora", "idle", 5 * MIN, quota=80.0)
        easy = self.add("easy", level="low")
        got = self.round()
        acts = [(n[1], n[2]) for n in got if n[0] == "ACT"]
        self.assertEqual(acts, [("dora", easy)], got)

    def test_loop_routes_hard_to_takes_first_and_fallback_when_busy(self):
        self.set("ada", "idle", 5 * MIN)
        self.set("dora", "idle", 5 * MIN, quota=80.0)
        hard = self.add("hard", level="high")
        got = self.round()
        acts = [(n[1], n[2]) for n in got if n[0] == "ACT"]
        self.assertEqual(acts, [("ada", hard)], got)

        # Mark ada busy -> next round hands hard to dora.
        self.set("ada", "busy", 0, wrote=self.now)
        got2 = self.round(60)
        acts2 = [(n[1], n[2]) for n in got2 if n[0] == "ACT"]
        self.assertEqual(acts2, [("dora", hard)], got2)

    def test_loop_splits_ready_easy_and_hard_to_right_members(self):
        self.set("ada", "idle", 5 * MIN)
        self.set("dora", "idle", 5 * MIN, quota=80.0)
        easy = self.add("easy", priority=1, level="low")
        hard = self.add("hard", priority=2, level="high")
        got = self.round()
        acts = {(n[1], n[2]) for n in got if n[0] == "ACT"}
        self.assertEqual(acts, {("ada", hard), ("dora", easy)}, got)

    def test_prepare_timed_prefers_takes_first_for_hard_and_first_for_easy(self):
        with eng.data() as db:
            loop.value(db, "mode", "live")
        self.set("ada", "idle", 5 * MIN)
        self.set("dora", "idle", 5 * MIN, quota=80.0)
        due = time.strftime("%H:%M", time.localtime(self.now + 3 * MIN))
        hard = self.add("timed hard", priority=1, level="high", not_before=due)
        easy = self.add("timed easy", priority=1, level="low", not_before=due)
        self.round()
        with eng.data() as db:
            res = loop.value(db, "reservations") or {}
        self.assertEqual(res[str(hard)]["member"], "ada", res)
        self.assertEqual(res[str(easy)]["member"], "dora", res)


if __name__ == "__main__":
    unittest.main()
