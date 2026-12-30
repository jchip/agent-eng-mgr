"""New names, windows and members. Here a member's id is never its name. The mistakes in the names are real ones."""
import json, os, subprocess, sys, time, unittest
from unittest import mock

from test_eng import ROOT, Case, eng
from test_window import Windows
import loop, shuffle, window


def ids(self):
    """The example team as it is in the file: m1 is ada, m2 is ben, m3 is cleo, m4 is dora. Without panes."""
    with open(os.path.join(ROOT, "team.example.json")) as f: cfg = json.load(f)
    for m in cfg["members"].values(): m.pop("pane")
    cfg["meta"]["project"] = "one"; return cfg


def named(cfg, **new):
    for i, name in new.items(): cfg["members"][i]["name"] = name
    return cfg


class Team(Case):
    def setUp(self):
        super().setUp(); os.remove(os.path.join(self.team, "team.json")); eng.config(None, json.dumps(ids(self)))
        p = mock.patch.dict(os.environ); p.start(); self.addCleanup(p.stop); os.environ.pop("TMUX_PANE", None)

    def cfg(self): return eng.team()
    def apply(self, cfg): return shuffle.apply("lead", json.dumps(cfg))

    def eng(self, *a, pane=None):
        with mock.patch.dict(os.environ, {"TMUX_PANE": pane} if pane else {}): return eng.do(*self.args(a))

    def args(self, a):
        a = vars(eng.parser().parse_args([str(x) for x in a])); return a.pop("cmd"), a.pop("who"), {k: v for k, v in a.items() if k != "dir"}

    def rows(self):
        with eng.data() as db: return {t: [tuple(r) for r in db.execute(f"SELECT * FROM {t}")] for t in ("task", "task_who", "worked_on", "report", "message", "old_name")}

    def test_a_plan_changes_nothing(self):
        a = self.add(only=["cleo"]); self.eng("next", "--from", "cleo"); before = (self.rows(), self.cfg())
        cfg = named(self.cfg(), m1="ben", m2="ada"); del cfg["members"]["m3"]; cfg["hands"] = {"m3": "m4"}; cfg["members"]["m5"] = {**cfg["members"]["m2"], "name": "eve"}
        out = shuffle.plan("lead", json.dumps(cfg))
        for text in ("PLAN, nothing was changed", "renamed: ada -> ben (m1)\n", "renamed: ben -> ada (m2)", "new: eve (m5)", "leaves: cleo (m3). Its session stays open", f"task {a} of cleo goes to dora"): self.assertIn(text, out)
        self.assertEqual((self.rows(), self.cfg()), before); self.assertFalse(os.path.exists(os.path.join(self.team, "team.before.json")))

    def test_a_swap_moves_no_task_and_each_hears_its_name_once(self):
        a, b = self.add(only=["ada"]), self.add(only=["ben"]); self.eng("next", "--from", "ada"); self.eng("next", "--from", "ben"); before = self.rows()
        self.apply(named(self.cfg(), m1="ben", m2="ada")); after = self.rows()
        self.assertEqual({**after, "old_name": 0}, {**before, "old_name": 0}); self.assertEqual(sorted(after["old_name"]), [("ada", "m1"), ("ben", "m2")])
        self.assertIn(f"State: RUNNING (ben)", eng.show(a)); self.assertIn("Only: ben", eng.show(a)); self.assertIn("ben: started", eng.show(a))
        out = self.eng("next", "--from", "m1"); self.assertIn("Your name is ben now (before: ada). The lead is lead\n", out); self.assertIn(f"Task {a} ", out)
        self.assertIn("--from m1", out); self.assertNotIn("Your name", self.eng("next", "--from", "m1"))
        self.assertIn("Your name is ada now", self.eng("report", b, "GREEN", "a part", "--from", "m2"))
        self.assertNotIn("Your name", self.eng("next", "--from", "cleo"))
        c = self.add(only=["ada"]); self.assertIn("Only: ada", eng.show(c)); self.assertIn(("m2",), [r[1:2] for r in self.rows()["task_who"] if r[0] == c])
        self.assertIn("ada is out", self.eng("out", "ada", "rests", "--from", "lead")); self.assertEqual(self.cfg()["members"]["m2"]["out"], "rests")

    def test_a_report_under_an_old_name(self):
        cfg = self.cfg(); cfg["members"]["m1"]["pane"] = "%1"; eng.config("lead", json.dumps(cfg)); a = self.add(only=["ada"]); self.eng("next", "--from", "ada")
        self.apply(named(self.cfg(), m1="zoe")); self.assertIn("stored", self.eng("report", a, "GREEN", "one", "--from", "ada"))       # nobody else has it
        with mock.patch("window.moves", lambda cfg: ([], [])): self.apply(named(self.cfg(), m2="ada"))
        b = self.add(only=["ada"]); self.assertIn(f"Task {b} ", self.eng("next", "--from", "ada")); self.assertEqual(self.task(b)["member"], "m2")   # who has it now
        self.assertIn("stored", self.eng("report", a, "GREEN", "two", "--from", "ada", pane="%1"))                                      # its window says who
        with eng.data() as db: self.assertEqual(eng.col(db, "SELECT member FROM report"), ["m1", "m1"])

    def test_a_name_that_a_removed_member_had(self):
        cfg = self.cfg(); del cfg["members"]["m3"]; self.apply(cfg); self.no("cleo is not a member", self.eng, "next", "--from", "cleo")
        self.apply(named(self.cfg(), m4="cleo")); a = self.add(only=["cleo"])
        self.assertIn(f"Task {a} ", self.eng("next", "--from", "cleo")); self.assertIn("stored", self.eng("report", a, "GREEN", "one", "--from", "cleo"))
        with eng.data() as db: self.assertEqual(eng.col(db, "SELECT member FROM report"), ["m4"])
        self.assertIn("cleo is out", self.eng("out", "cleo", "rests", "--from", "lead")); self.assertEqual(self.cfg()["members"]["m4"]["out"], "rests")
        # The new holder gives it up too. It is the only one left who had it, so the old name still leads to it.
        self.apply(named(self.cfg(), m4="eve")); self.assertEqual(sorted(self.rows()["old_name"]), [("cleo", "m3"), ("cleo", "m4"), ("dora", "m4")])
        self.assertEqual([eng.whose(n) for n in ("cleo", "dora", "eve", "m4")], ["m4"] * 4)

    def test_which_member_had_an_old_name(self):
        for new in (dict(m1="x1", m2="ada"), dict(m2="x2", m3="ada"), dict(m3="x3")): self.apply(named(self.cfg(), **new))
        self.no("ada is a name that 3 members had. Who is it: --from m1 or --from m2 or --from m3?", eng.whose, "ada")
        self.assertEqual([eng.whose("ada", lambda: who) for who in ("m1", "m3")], ["m1", "m3"])                                        # the window decides
        for other in (None, "m4", "lead"): self.no("Who is it", eng.whose, "ada", lambda: other)
        cfg = self.cfg(); del cfg["members"]["m1"]; self.apply(cfg)
        self.no("ada is a name that 2 members had. Who is it: --from m2 or --from m3?", eng.whose, "ada", lambda: "m1")
        self.apply(named(self.cfg(), m4="ada"))
        self.assertEqual([eng.whose("ada", here) for here in (None, lambda: None, lambda: "m1", lambda: "lead", lambda: "m2")], ["m4"] * 4 + ["m2"])

    def test_ids_groups_and_leads_come_before_names(self):
        with eng.data() as db: db.executemany("INSERT INTO old_name VALUES (?, 'm1')", [("m2",), ("lead",), ("red",)])
        here = mock.Mock(return_value="m1")
        self.assertEqual([eng.whose(n, here) for n in ("m2", "lead", "red", "nobody")], ["m2", "lead", "red", "nobody"]); here.assert_not_called()

    def test_who_leaves(self):
        a, b, c = self.add(only=["cleo"]), self.add(), self.add(); self.eng("next", "--from", "cleo"); eng.start
        with eng.data() as db: cfg = self.cfg(); eng.put(db, a, state="WAITS", hold="stop it"); eng.start(db, cfg, eng.get(db, b), "m3")
        new = self.cfg(); del new["members"]["m3"]
        self.no(f"members.m3: can't go, task {a} names it", self.apply, new); self.edit(a, only=[])
        self.no("hands.m3: must be the id", self.apply, {**new, "hands": {"m3": "m9"}}); self.assertEqual(self.task(b)["member"], "m3")
        out = self.apply(new); self.assertIn(f"task {a} of cleo goes to anybody, still stopped", out)
        t = self.task(a); self.assertEqual((t["state"], t["hold"], t["member"]), ("WAITS", "stop it", None))
        t = self.task(b); self.assertEqual((t["state"], t["note"], t["member"]), ("READY", "cleo left.", None))
        self.no("cleo is not a member", self.eng, "next", "--from", "cleo"); self.assertEqual(self.task(c)["state"], "READY")

    def test_who_leaves_only_in_never_is_dropped_and_taken_out(self):
        a = self.add(never=["cleo"])
        b = self.add(); self.eng("next", "--from", "cleo", "--task", b)
        eng.free_task("m3", b, "cannot do")
        new = self.cfg(); del new["members"]["m3"]
        plan_out = shuffle.plan("lead", json.dumps(new))
        self.assertIn("PLAN, nothing was changed", plan_out)
        with eng.data() as db:
            self.assertIn("m3", eng.names(db, a, "never"))                      # plan changed nothing
        out = self.apply(new)
        self.assertIn("DONE.", out)
        self.assertNotIn("m3", self.cfg()["members"])
        with eng.data() as db:
            self.assertNotIn("m3", eng.names(db, a, "never"))
            self.assertNotIn("m3", eng.names(db, b, "never"))
        # A member named in --only is still refused without hands
        c = self.add(only=["ben"]); new2 = self.cfg(); del new2["members"]["m2"]
        self.no(f"members.m2: can't go, task {c} names it", self.apply, new2)

    def test_who_leaves_hands_its_tasks_on(self):
        a = self.add(only=["cleo"]); self.eng("next", "--from", "cleo"); hard = self.add(level="high", kind="design"); cfg = self.cfg(); del cfg["members"]["m3"]; cfg["hands"] = {"m3": "m2"}
        with eng.data() as db: eng.put(db, hard, member="m3", state="READY")
        self.no(f"task {hard} can't go to ben: its level is high", self.apply, cfg)
        with eng.data() as db: eng.put(db, hard, member=None)
        self.apply(cfg); self.assertEqual((self.task(a)["member"], self.task(a)["state"]), ("m2", "READY")); self.assertIn(f"Task {a} ", self.eng("next", "--from", "ben"))
        self.assertNotIn("hands", self.cfg())

    def test_a_machine_is_not_taken_from_who_leaves(self):
        a = self.add(machines=["bench"]); self.eng("next", "--from", "cleo", "--task", a); cfg = self.cfg(); del cfg["members"]["m3"]
        self.no(f"task {a} of cleo holds bench", self.apply, cfg); self.assertEqual(self.used(), {"bench": a})

    def test_back(self):
        self.no("no aem team apply yet", shuffle.back, "lead"); first = self.cfg(); self.apply(named(self.cfg(), m1="ben", m2="ada")); self.eng("next", "--from", "m1")
        self.eng("out", "ben", "stop", "--from", "lead"); self.assertIn("renamed: ben -> ada (m1)", self.eng("team", "back", "--from", "lead"))
        self.assertEqual(self.cfg(), named({**first, "members": {**first["members"], "m1": {**first["members"]["m1"], "out": "stop"}}})); self.assertEqual(self.eng("next", "--from", "m2").count("Your name"), 0)
        self.assertIn("Your name is ada now (before: ben)", self.eng("next", "--from", "m1"))

    def test_what_is_refused(self):
        for change, why in ((dict(m1="ben"), "members.m2.name: m1 has it too"), (dict(m1="m2"), "m2 is the id of another"), (dict(m1="lead"), "or a lead"), (dict(m1="a;b"), "can have only letters"),
                            (dict(m1="-x"), "can have only letters"), (dict(m1="a\nb"), "can have only letters"), (dict(m1="red"), "red is also the name of a member")):
            self.no(why, self.apply, named(self.cfg(), **change))
        self.no("only lead can change the team", shuffle.apply, "m1", json.dumps(self.cfg())); self.no("not a team", shuffle.apply, "lead", "[1]"); self.no("not a team", shuffle.apply, "lead", "{")
        self.no("members.m1.name: changes only with aem team apply", eng.config, "lead", json.dumps(named(self.cfg(), m1="zoe")))
        for pane in ("1", "%", "%1 ;x", "t:1"): cfg = self.cfg(); cfg["members"]["m1"]["pane"] = pane; self.no("m1.pane: must be the number", self.apply, cfg)
        cfg = self.cfg(); cfg["members"]["m1"]["window"] = 3; self.no("ada: no pane has the session name ada", self.apply, cfg)


class Moves(Windows):
    """Real windows, of the test's own tmux server."""
    def setUp(self):
        super().setUp(); self.settings(lambda c: c["members"]["ada"].pop("pane")); self.tmux("kill-window", "-t", "t:1")
        cfg = ids(self); cfg["meta"]["tmux"] = os.path.join(self.dir, "own"); self.panes = {}
        for i, name in (("m1", "ada"), ("m2", "ben"), ("m3", "cleo")): cfg["members"][i]["pane"] = self.window(name)
        os.remove(os.path.join(self.team, "team.json")); eng.config(None, json.dumps(cfg)); self.live()

    def got(self, who):
        time.sleep(0.2)
        try:
            with open(os.path.join(self.dir, who + ".got")) as f: return f.read().splitlines()
        except FileNotFoundError: return []

    def at(self): return {i: int(self.tmux("display-message", "-p", "-t", m["pane"], "#{window_index}")) for i, m in eng.team()["members"].items() if m.get("pane")}
    def apply(self, cfg): return shuffle.apply("lead", json.dumps(cfg))
    def names(self): return eng.status()["names"]

    def test_a_swap_while_one_is_busy(self):
        busy = eng.team()["members"]["m2"]["pane"]; self.busy(True)
        self.apply(named(eng.team(), m1="ben", m2="ada")); loop.one_round()
        self.assertEqual((self.got("ada"), self.got("ben")), (["/rename ben"], [])); loop.one_round()
        self.assertEqual((self.names()["m1"], self.names()["m2"]), ("ben", "its-old-name, will be ada")); self.assertIn("its-old-name, will be ada", eng.screen(eng.status()))
        with eng.data() as db: self.assertEqual(eng.col(db, "SELECT text FROM notice WHERE text LIKE '%gone%'"), [])
        self.busy(False); loop.one_round(); self.assertEqual((self.got("ada"), self.got("ben")), (["/rename ben"], ["/rename ada"]))
        loop.one_round(); loop.one_round(); self.assertEqual((self.got("ada"), self.got("ben")), (["/rename ben"], ["/rename ada"])); self.assertEqual(self.names()["m2"], "ada")
        self.assertEqual(self.got("cleo"), ["/rename cleo"])

    def busy(self, on):
        real = REAL_CLAUDE
        def claude(pane, seat): s = real(pane, seat); return {**s, "state": "busy"} if on and pane == eng.team()["members"]["m2"]["pane"] else s
        p = mock.patch("loop.claude", claude); p.start(); self.addCleanup(p.stop)

    def test_a_second_plan_in_the_middle_of_the_first(self):
        self.busy(True); self.apply(named(eng.team(), m1="ben", m2="ada")); loop.one_round(); self.apply(named(eng.team(), m1="ada", m2="eve")); self.busy(False)
        for _ in range(3): loop.one_round()
        self.assertEqual((self.got("ada"), self.got("ben")), (["/rename ben", "/rename ada"], ["/rename eve"]))
        shuffle.back("lead"); loop.one_round(); self.assertEqual((self.got("ada")[2:], self.got("ben")[1:]), (["/rename ben"], ["/rename ada"]))

    def test_a_text_in_the_input_line(self):
        pane = eng.team()["members"]["m1"]["pane"]; self.tmux("send-keys", "-t", pane, "half a thought"); self.apply(named(eng.team(), m1="zoe"))
        time.sleep(0.2); loop.one_round(); self.assertEqual(self.got("ada"), []); self.assertIn("half a thought\n", self.tmux("capture-pane", "-p", "-t", pane))
        self.tmux("send-keys", "-t", pane, "Enter"); self.until(lambda: self.got("ada")); time.sleep(0.5)
        loop.one_round(); self.assertEqual(self.got("ada"), ["half a thought", "/rename zoe"])

    def test_grey_suggestion_allows_rename(self):
        pane = eng.team()["members"]["m1"]["pane"]
        self.assertIn("Try this", self.tmux("capture-pane", "-p", "-t", pane))
        self.apply(named(eng.team(), m1="zoe")); loop.one_round()
        self.assertEqual(self.got("ada"), ["/rename zoe"])

    def test_a_member_that_starts_again(self):
        pane = eng.team()["members"]["m1"]["pane"]; self.busy(True); self.apply(named(eng.team(), m1="zoe"))
        self.tmux("respawn-pane", "-k", "-t", pane, "-e", f"HOME={self.dir}", sys.executable, os.path.join(ROOT, "tests", "fake_member.py"), "ada")
        self.until(lambda: "status" in self.tmux("capture-pane", "-p", "-t", pane)); loop.one_round(); self.assertEqual(self.got("ada"), ["/rename zoe"]); self.assertEqual(self.names()["m1"], "its-old-name, will be zoe")
        loop.one_round(); self.assertEqual(self.names()["m1"], "zoe")
        self.tmux("respawn-pane", "-k", "-t", pane, "-e", f"HOME={self.dir}", sys.executable, os.path.join(ROOT, "tests", "fake_member.py"), "ada")
        self.until(lambda: "status" in self.tmux("capture-pane", "-p", "-t", pane))
        loop.one_round(); self.assertEqual(self.got("ada"), ["/rename zoe", "/rename zoe"])

    def test_a_member_moves_to_a_new_socket(self):
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "90", "-y", "30", "cat", server="srv2")
        self.addCleanup(self.tmux, "kill-server", server="srv2")
        p1 = self.window("ada2", server="srv2")
        cfg = eng.team(); cfg["meta"]["tmux"] = os.path.join(self.dir, "srv2")
        for i in ("m2", "m3"): cfg["members"][i].pop("pane", None)
        cfg["members"]["m1"]["pane"] = p1; cfg["members"]["m1"]["name"] = "zoe"
        self.apply(cfg); loop.one_round()
        self.assertEqual(self.got("ada2"), ["/rename zoe"])

    def test_new_members_join_a_running_team_and_get_work(self):
        existing = self.add("keep going", only=["m1"]); self.gets("m1", existing)
        p5 = self.window("eve"); p6 = self.window("fay")
        say = [sys.executable, "-c", "print('idle 50000 80.0')"]
        cfg = eng.team()
        cfg["members"]["m5"] = {"name": "eve", "group": "green", "levels": ["low", "medium"], "pane": p5}
        cfg["members"]["m6"] = {"name": "fay", "group": "green", "levels": ["low", "medium"], "pane": p6, "state": say}
        self.assertIn("new: eve (m5)", shuffle.plan("lead", json.dumps(cfg)))
        self.apply(cfg)
        t_eve = self.add("work for eve", only=["eve"]); t_fay = self.add("work for fay", only=["fay"])
        self.later += 200; loop.one_round()
        self.assertEqual(self.got("eve"), ["/rename eve"])
        self.assertEqual(self.got("fay"), [])
        self.later += 200; loop.one_round()
        self.assertEqual(self.got("eve"), ["/rename eve", loop.line("next", "m5")])
        words = self.got("eve")[1].split()[1:]
        out = subprocess.run(words, capture_output=True, text=True, cwd="/").stdout
        self.assertIn("Your name is eve. The lead is lead", out)
        self.assertIn(f"YOUR TASK\nTask {t_eve} ", out)
        self.assertEqual(self.task(t_eve)["state"], "RUNNING")
        self.assertIn(f"YOUR TASK\nTask {t_fay} ", eng.next_task("m6"))
        self.assertEqual(self.task(existing)["state"], "RUNNING")
        self.assertEqual(self.task(existing)["member"], "m1")

    def test_without_a_pane_nothing_is_typed_anywhere(self):
        before = self.screens(); self.apply(named(eng.team(), m4="zoe")); 
        with mock.patch("window.type_line", side_effect=lambda cfg, pane, text, **k: self.typed.append((pane, text))): self.typed = []; loop.one_round()
        self.assertEqual({p for p, _ in self.typed}, {m["pane"] for m in eng.team()["members"].values() if m.get("pane")}); self.assertNotIn("/rename zoe", [t for _, t in self.typed]); self.assertEqual(self.screens(), before)

    def screens(self): return [self.tmux("capture-pane", "-p", "-t", p) for p in self.tmux("list-panes", "-a", "-F", "#{pane_id}").split()]

    def test_dry_types_no_name(self):
        loop.mode("lead", "dry"); self.apply(named(eng.team(), m1="zoe")); loop.one_round(); self.assertEqual(self.got("ada"), [])
        with open(os.path.join(self.team, "loop.log")) as f: self.assertIn('WOULD type to zoe "/rename zoe": its session is called its-old-name', f.read())
        with mock.patch("time.time", return_value=1_700_000_000.0):
            self.apply(named(eng.team(), m1="amy")); loop.one_round()
            self.apply(named(eng.team(), m1="bea")); loop.one_round()
        with eng.data() as db:
            untold = eng.col(db, "SELECT key FROM notice WHERE types = 'rename' AND member = 'm1' AND told IS NULL")
        self.assertEqual(len(untold), 1)

    def test_no_name_is_typed_before_the_first_apply(self): loop.one_round(); self.assertEqual(self.got("ada"), [])

    def test_windows_change_places(self):
        self.assertEqual(self.at(), {"m1": 1, "m2": 2, "m3": 3}); cfg = eng.team(); self.tmux("select-window", "-t", "t:2"); looked = self.tmux("display-message", "-p", "-t", "t:", "#{window_id}")
        for i, n in (("m1", 2), ("m2", 1), ("m3", 7)): cfg["members"][i]["window"] = n
        self.assertIn("PLAN", shuffle.plan("lead", json.dumps(cfg))); self.assertEqual(self.at(), {"m1": 1, "m2": 2, "m3": 3})
        self.assertNotIn("NOT MOVED", self.apply(cfg)); self.assertEqual(self.at(), {"m1": 2, "m2": 1, "m3": 7}); self.assertEqual(self.tmux("display-message", "-p", "-t", "t:", "#{window_id}"), looked)
        self.assertEqual(self.got("ada") + self.got("ben"), [])

    def test_a_number_that_is_taken(self):
        cfg = eng.team(); cfg["members"]["m1"]["window"] = 0; self.no("ada: window 0 is taken by another window", self.apply, cfg)
        cfg["members"]["m1"]["window"] = 3; self.no("ada: window 3 is taken", self.apply, cfg)
        cfg["members"]["m2"]["window"] = 3; cfg["members"]["m3"]["window"] = 9; self.no("two members want window 3", self.apply, cfg)
        cfg = eng.team(); cfg["members"]["m1"].update(window=5, pane="%999"); self.no("ada: its pane %999 isn't there", self.apply, cfg); self.assertEqual(self.at(), {"m1": 1, "m2": 2, "m3": 3})

    def test_a_window_that_does_not_move_is_named(self):
        cfg = eng.team(); cfg["members"]["m1"]["window"] = 8
        with mock.patch("window.move"): self.assertIn("NOT MOVED: window of ada", self.apply(cfg))


REAL_CLAUDE = loop.claude
if __name__ == "__main__":
    unittest.main()
