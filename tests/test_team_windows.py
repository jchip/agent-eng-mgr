"""eng team reshuffle on a tmux server of the test's own. The members are cat, the loop is the real eng run."""
import itertools, json, os, subprocess, sys, unittest
from unittest import mock

from test_eng import ROOT, Case, eng
from test_window import Windows
import loop, shuffle, team_windows, window


class Steps(unittest.TestCase):
    def test_every_order_ends_right_and_keeps_the_others_in_order_at_each_step(self):
        for order in itertools.permutations("lmnxyz"):
            for team in ("lmn", "l", "lmnxyz"):
                others = [w for w in order if w not in team]
                for active in order:
                    now = list(order)
                    for w, side, target in team_windows.steps(order, list(team), active):
                        self.assertNotEqual(w, active)
                        now.remove(w); now.insert(now.index(target) + (side == "-a"), w)
                        self.assertEqual([w for w in now if w not in team], others)
                    self.assertEqual(now, [*team, *others], (order, team, active))
                    self.assertEqual(team_windows.steps(now, list(team), active), [])


class Fixture(Windows):
    """Windows 1 loop, 2 ben, 3 lead, 4 ada, 7 cleo, others 5 and 8. dora is out and has none."""
    def setUp(self):
        Case.setUp(self)
        p = mock.patch.dict(os.environ, HOME=self.dir); p.start(); self.addCleanup(p.stop); os.environ.pop("TMUX_PANE", None)
        self.addCleanup(self.tmux, "kill-server")
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "90", "-y", "30", "cat")
        self.tmux("set", "-g", "base-index", "1"); self.tmux("set", "-g", "automatic-rename", "off"); self.tmux("move-window", "-s", "t:0", "-t", "t:1")
        self.tmux("rename-window", "-t", "t:1", "loop")
        self.p = {"loop": self.tmux("display-message", "-p", "-t", "t:1", "#{pane_id}")}
        for n, name in ((2, "ben"), (3, "lead"), (4, "ada"), (5, "x"), (7, "cleo"), (8, "y")): self.p[name] = self.new(n, name)
        self.tmux("select-window", "-t", "t:4")
        self.settings(self.team_of)

    def new(self, n, name): return self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-n", name, "-t", f"t:{n}", "cat")

    def team_of(self, c):
        c["meta"]["lead_panes"] = {"lead": self.p["lead"]}
        for name, m in c["members"].items():
            m.pop("pane", None); m.update(agent="agy")
            m.update({"pane": self.p[name]} if name in self.p else {"out": "rests"})

    def rows(self):
        """{name: number} by pane, not by the window's name."""
        got = dict(r.split() for r in self.tmux("list-panes", "-s", "-t", "t", "-F", "#{pane_id} #{window_index}").splitlines())
        return {name: int(got[p]) for name, p in self.p.items() if p in got}

    def facts(self): return sorted(self.tmux("list-panes", "-s", "-t", "t", "-F", "#{window_id} #{pane_id} #{pane_pid} #{window_name} #{window_active}").splitlines())
    def go(self, do=True, **k): return shuffle.reshuffle("lead", do, k.get("loop_pane", self.p["loop"]))
    def saved(self):
        with open(os.path.join(self.team, "team.json"), "rb") as f: return f.read()
    def numbers(self): return {i: m.get("window") for i, m in eng.team()["members"].items()}

    def refused(self, why, *a, **k):
        before = (self.rows(), self.facts(), self.saved()); self.no(why, self.go, *a, **k)
        self.assertEqual((self.rows(), self.facts(), self.saved()), before)


WAS = {"loop": 1, "ben": 2, "lead": 3, "ada": 4, "x": 5, "cleo": 7, "y": 8}
WILL = {"lead": 1, "loop": 2, "ada": 3, "ben": 4, "cleo": 5, "x": 6, "y": 7}


class Order(Fixture):
    def test_plan_then_apply_then_nothing_with_renumber_on_and_off(self):
        facts, text = self.facts(), self.saved()
        self.assertEqual(self.rows(), WAS); out = self.go(False)
        for line in ("PLAN, nothing was changed", "lead: window 3 -> 1", "cleo: window 7 -> 5", "window 8 -> 7", "team.json: cleo has window 5", "dora: is out"): self.assertIn(line, out)
        self.assertEqual((self.rows(), self.facts(), self.saved()), (WAS, facts, text))
        for how in ("on", "off"):
            self.tmux("set", "-g", "renumber-windows", how)
            with self.subTest(how):
                self.assertIn("DONE", self.go()); self.assertEqual(self.rows(), WILL); self.assertEqual(self.facts(), facts)
                self.assertEqual(self.numbers(), {"ada": 3, "ben": 4, "cleo": 5, "dora": None})
                real, calls = window.tmux, []
                with mock.patch("window.tmux", lambda cfg, *w: (calls.append(w[0]), real(cfg, *w))[1]): self.go()
                self.assertNotIn("if-shell", calls); self.assertEqual(window.wanted(eng.team())[0], {}); eng.status()
                with mock.patch("eng.write", side_effect=AssertionError): self.assertIn("the windows are in order", self.go())
            self.tmux("move-window", "-d", "-s", "t:7", "-t", "t:9"); self.tmux("move-window", "-d", "-s", "t:1", "-t", "t:12")

    def test_the_selected_window_stays_whoever_it_is(self):
        for name in WAS:
            self.tmux("swap-window", "-d", "-s", self.p["lead"], "-t", self.p["y"]); self.tmux("select-window", "-t", self.p[name])
            facts, x, y = self.facts(), self.rows()["x"], self.rows()["y"]; self.go()
            want = WILL if x < y else {**WILL, "x": 7, "y": 6}
            self.assertEqual((self.rows(), self.facts()), (want, facts), name)

    def test_two_members_in_one_window_and_base_index_0(self):
        self.tmux("set", "-g", "base-index", "0"); self.tmux("join-pane", "-d", "-s", self.p["cleo"], "-t", self.p["ada"]); self.go()
        self.assertEqual(self.rows(), {"lead": 0, "loop": 1, "ada": 2, "cleo": 2, "ben": 3, "x": 4, "y": 5}); self.assertEqual(self.numbers()["cleo"], 2)

    def test_only_the_numbers_in_the_file_are_old(self):
        self.go(); self.settings_window("ada", 9); self.assertIn("team.json: ada has window 3, before 9", self.go()); self.assertEqual(self.numbers()["ada"], 3)

    def settings_window(self, who, n):
        cfg = eng.team(); cfg["members"][who]["window"] = n; eng.write(cfg)

    def test_the_way_back_works_after_it(self):
        for who in ("ada", "ben", "cleo"): self.settings_window(who, WAS[who])
        cfg = eng.team(); cfg["members"]["ada"]["name"] = "zoe"; shuffle.apply("lead", json.dumps(cfg)); self.go(); self.assertEqual(self.rows(), WILL)
        self.assertNotIn("NOT MOVED", shuffle.back("lead")); self.assertEqual(eng.team()["members"]["ada"]["name"], "ada")
        self.assertEqual((self.rows(), self.numbers()), (WILL, {"ada": 3, "ben": 4, "cleo": 5, "dora": None}))

    def test_the_loop_beside_the_lead_or_a_member_in_one_window(self):
        for name, want in (("lead", {"lead": 1, "loop": 1, "ada": 2, "ben": 3, "cleo": 4, "x": 5, "y": 6}), ("ada", {"lead": 1, "loop": 2, "ada": 2, "ben": 3, "cleo": 4, "x": 5, "y": 6})):
            self.tmux("join-pane", "-d", "-s", self.p["loop"], "-t", self.p[name]); self.go(); self.assertEqual(self.rows(), want)
            self.assertIn("the windows are in order", self.go())

    def test_a_pane_that_went_to_another_window_or_a_record_that_is_old(self):
        self.go(); self.tmux("split-window", "-d", "-t", self.p["ada"], "cat"); self.tmux("break-pane", "-d", "-s", self.p["ada"], "-t", "t:20")
        self.go(); self.assertEqual({n: self.rows()[n] for n in WILL}, {**WILL, "x": 7, "y": 8} if self.rows()["x"] == 7 else {**WILL, "x": 6, "y": 7})
        fresh = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "t:30", "-e", "ENG_MEMBER=ada", sys.executable, "-c", "import time; time.sleep(99)")
        self.until(lambda: loop.placed(eng.team())["members"]["ada"].get("pane") == fresh)
        old, self.p["ada"] = self.p["ada"], fresh; self.go(); self.assertEqual({n: self.rows()[n] for n in ("lead", "loop", "ada", "ben", "cleo")}, {n: WILL[n] for n in ("lead", "loop", "ada", "ben", "cleo")})
        self.assertEqual((eng.team()["members"]["ada"]["pane"], self.numbers()["ada"]), (old, 3)); self.assertIn("the windows are in order", self.go())

    def test_a_member_without_a_window(self):
        self.settings_window("dora", 3); self.assertIn("team.json: dora has no window, before 3", self.go()); self.assertIsNone(self.numbers()["dora"])
        def remote(c): c["members"]["dora"].update(send=["true"], state=["true"]); [c["members"]["dora"].pop(k) for k in ("out", "agent")]
        self.settings(remote); self.assertIn("dora: works without a tmux window, left out", self.go())

    def test_the_function_writes_nothing(self):
        text = self.saved(); cfg = loop.placed(eng.team()); cfg["meta"]["loop_pane"] = self.p["loop"]; before = json.dumps(cfg)
        new, lines = team_windows.reshuffle(cfg, True); self.assertEqual((self.saved(), json.dumps(cfg)), (text, before))
        self.assertEqual((new["members"]["ada"]["window"], self.rows()), (3, WILL)); self.assertTrue(lines)


class Refusals(Fixture):
    def test_only_the_lead(self):
        self.no("only lead can", shuffle.reshuffle, "ada", True, self.p["loop"]); self.assertEqual(self.rows(), WAS)

    def test_what_is_not_clear(self):
        self.refused("no pane of a running loop was found: add --loop-pane", loop_pane=None)
        for name in ("ada", "lead"): self.refused("it is the pane of a lead or a member", loop_pane=self.p[name])
        self.refused("loop: its pane %999 isn't in", loop_pane="%999")
        self.tmux("new-session", "-d", "-s", "u", "cat"); far = self.tmux("display-message", "-p", "-t", "u:", "#{pane_id}")
        self.refused(f"loop: its pane {far} isn't in the lead's session", loop_pane=far)
        self.settings(lambda c: c["members"]["dora"].update(pane=far)); self.refused("dora: its pane .* not in the session")
        self.settings(lambda c: c["members"]["dora"].pop("pane")); self.settings(lambda c: c["members"]["ada"].update(pane="%999")); self.refused("ada: its pane %999")
        self.settings(lambda c: c["members"]["ada"].update(pane=self.p["ada"])); self.settings(lambda c: c["meta"].pop("lead_panes")); self.refused("no window of a lead is known")
        self.settings(lambda c: c["meta"].update(lead_panes={"lead": "%998"})); self.refused("the lead's pane %998 isn't there")

    def test_the_saved_loop_pane(self):
        cfg = eng.team(); cfg["meta"]["loop_pane"] = self.p["loop"]
        with mock.patch("eng.faults", lambda cfg: []):
            eng.write(cfg); self.refused("meta.loop_pane is .*, not ", loop_pane=self.p["x"])
            cfg["meta"]["loop_pane"] = self.p["ada"]; eng.write(cfg); self.refused("it is the pane of a lead or a member", loop_pane=None)
            cfg["meta"]["loop_pane"] = self.p["loop"]; eng.write(cfg); self.go(loop_pane=None); self.assertEqual(self.rows(), WILL)
            self.assertEqual(eng.team()["meta"]["loop_pane"], self.p["loop"]); self.assertIn("the windows are in order", self.go())

    def test_an_out_member_with_two_claims_is_not_left_out(self):
        cfg = loop.placed(eng.team()); cfg["meta"]["loop_pane"] = self.p["loop"]; cfg["lost"]["dora"] = "more than one claim: x"
        self.no("dora: more than one claim", team_windows.reshuffle, cfg, True); self.assertEqual(self.rows(), WAS)

    def test_linked_windows_and_session_groups(self):
        self.tmux("new-session", "-d", "-s", "u", "cat"); self.tmux("link-window", "-d", "-s", "t:5", "-t", "u:9"); self.refused("window 5 .* linked")
        self.tmux("unlink-window", "-t", "u:9"); self.tmux("link-window", "-d", "-s", "t:5", "-t", "t:11"); self.refused("linked")
        self.tmux("unlink-window", "-t", "t:11"); self.tmux("new-session", "-d", "-s", "v", "-t", "t"); self.refused("session group")

    def test_after_a_tmux_restart(self):
        with eng.data() as db: loop.value(db, "tmux", ["1", "2"])
        self.refused("tmux restarted")

    def test_somebody_changes_the_windows_after_the_plan(self):
        real = window.tmux
        for change in (("new-window", "-d", "-t", "t:20", "cat"), ("select-window", "-t", "t:2"), ("swap-window", "-d", "-s", "t:5", "-t", "t:8"), ("move-window", "-d", "-s", "t:20", "-t", "t:21"),
                       ("split-window", "-d", "-t", "t:5", "cat")):
            def tmux(cfg, *w):
                if w[0] == "if-shell": self.tmux(*change); self.now = (self.rows(), self.facts())
                return real(cfg, *w)
            text = self.saved()
            with mock.patch("window.tmux", tmux): self.no("the windows changed meanwhile. Nothing was moved", self.go)
            self.assertEqual((self.rows(), self.facts(), self.saved()), (*self.now, text), change)

    def test_a_move_that_fails_halfway_is_told_and_the_next_run_mends_it(self):
        real, text = team_windows.steps, self.saved()
        with mock.patch("team_windows.steps", lambda *a: [*real(*a)[:2], ("@999", "-a", "@998"), *real(*a)[2:]]): self.no("tmux refused a move. They are not as they were", self.go)
        self.assertEqual(self.saved(), text); self.go(); self.assertEqual(self.rows(), WILL)

    def test_a_wrong_end_is_told(self):
        text = self.saved()
        with mock.patch("team_windows.steps", lambda *a: []): self.no("not in the planned order", self.go)
        self.assertEqual(self.saved(), text)

    def test_new_settings_meanwhile(self):
        real = loop.placed
        def placed(cfg, *a): out = real(cfg, *a); self.settings(lambda c: c["members"]["dora"].update(out="other")); return out
        with mock.patch("loop.placed", placed): self.no("the settings changed meanwhile", self.go)
        self.assertEqual(self.rows(), WAS)


class RunningLoop(Fixture):
    def test_the_real_loop_is_found_and_goes_on_and_the_command_line_works(self):
        run = [sys.executable, os.path.join(ROOT, "eng", "eng.py")]
        def cli(*a): return subprocess.run([*run, "team", *a, "--from", "lead"], capture_output=True, text=True, timeout=30)
        self.addCleanup(subprocess.run, [*run, "run", "--stop"], capture_output=True, timeout=30)
        self.tmux("respawn-pane", "-k", "-t", self.p["loop"], "-e", f"ENG_DIR={self.team}", "-e", f"HOME={self.dir}", "-e", f"TMUX_TMPDIR={self.dir}", *run, "run")
        self.until(lambda: team_windows._running_loop(eng.team()) == self.p["loop"]); facts = self.facts()
        self.refused("the loop runs in", loop_pane=self.p["x"])
        out = cli("reshuffle"); self.assertIn("PLAN", out.stdout, out.stderr); self.assertEqual(self.rows(), WAS)
        out = cli("reshuffle", "--apply"); self.assertIn("DONE", out.stdout, out.stderr); self.assertEqual((self.rows(), self.facts()), (WILL, facts))
        self.assertEqual(team_windows._running_loop(eng.team()), self.p["loop"]); self.assertIn("the windows are in order", cli("reshuffle", "--loop-pane", self.p["loop"]).stdout)
        self.assertIn("takes no FILE", cli("reshuffle", "x").stderr); self.assertIn("only for eng team reshuffle", cli("back", "--apply").stderr)


if __name__ == "__main__":
    unittest.main()
