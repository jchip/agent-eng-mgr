"""A member's pane is looked up each round: by the session's name, or by ENG_MEMBER in the pane's programs."""
import json, os, subprocess, sys, time, unittest
from unittest import mock

from test_eng import ROOT, eng
from test_window import FAKE, Windows
import loop, shuffle, window

STATUS = [sys.executable, "-c", "import sys; open(sys.argv[2], 'a').write(sys.argv[1] + '\\n'); print('idle 0 90.0')", "{pane}"]
SEND = [sys.executable, "-c", "import sys; open(sys.argv[2], 'a').write(sys.argv[1] + ' ' + sys.stdin.read())", "{pane}"]


class Names(Windows):
    """ada is Claude Code, ben is another tool. The others are out."""
    def setUp(self):
        super().setUp()
        self.first = self.pane()
        self.seen, self.sent = os.path.join(self.dir, "seen"), os.path.join(self.dir, "sent")
        def change(c):
            for who in ("ben", "cleo", "dora"): c["members"][who]["out"] = "not here"
            c["members"]["ada"].pop("pane")
        self.settings(change)

    def call(self, name, pane):
        """The session in this pane has this name now, as after /rename."""
        self.tmux("send-keys", "-t", pane, f"/rename {name}", "Enter")
        self.until(lambda: self.named().get(pane) == name)

    def named(self): return {p: s.get("name") for p, s in loop.tops(window.seats(eng.team())).items()}
    def where(self, who="ada"): return loop.placed(eng.team())["members"][who].get("pane")
    def lost(self, who="ada"): return loop.placed(eng.team())["lost"].get(who)

    def tool(self, *env, code="import time; time.sleep(60)"):
        """A window whose first program is a shell, and the tool runs below it, as with a real member."""
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", *env, f"'{sys.executable}' -c '{code}'; true")
        self.until(lambda: self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}") in
                   subprocess.run(["ps", "-axo", "ppid="], capture_output=True, text=True).stdout.split()); return pane

    def ben(self, **more):
        def change(c):
            c["members"]["ben"].pop("out", None)
            c["members"]["ben"].update(state=[*STATUS, self.seen], send=[*SEND, self.sent], **more)
        self.settings(change)

    def lines(self, file):
        try:
            with open(file) as f: return f.read().splitlines()
        except FileNotFoundError: return []


class Claude(Names):
    def test_found_by_name_and_followed_into_another_pane(self):
        self.call("ada", self.first); self.assertEqual(self.where(), self.first)
        a = self.add(only=["ada"]); self.live(); self.round(200); self.typed(1); self.gets("ada", a); self.done("ada", a)
        self.tmux("kill-pane", "-t", self.first); new = self.window("ada"); self.call("ada", new); self.assertEqual(self.where(), new)
        self.add(only=["ada"]); self.round(200); self.round(200); self.typed(2)

    def test_the_name_wins_over_a_wrong_number(self):
        other = self.window("cleo"); self.call("ada", self.first); self.settings(lambda c: c["members"]["ada"].update(pane=other))
        self.assertEqual(self.where(), self.first); self.add(only=["ada"]); self.live(); self.round(200)
        self.typed(1); self.assertEqual(self.lines(os.path.join(self.dir, "cleo.got")), [])

    def test_the_number_counts_until_a_session_has_the_name(self):
        self.assertIsNone(self.where()); self.settings(lambda c: c["members"]["ada"].update(pane=self.first)); self.assertEqual(self.where(), self.first)

    def test_nobody_has_the_name(self):
        self.add(only=["ada"]); self.live(); self.assertEqual(self.round(200), [])
        self.assertIn("no pane has the session name ada. AEM types nothing to it", self.round(130)[0]); self.assertEqual(self.got_file(), [])
        self.assertEqual(self.round(600), [])                                       # told once
        self.call("ada", self.first); self.round(200); self.round(200); self.assertIn(self.line("next"), self.got_file())      # the control

    def typed(self, n): self.until(lambda: self.got_file() == [self.line("next")] * n)
    def got_file(self): return [x for x in self.lines(os.path.join(self.dir, "ada.got")) if not x.startswith("/rename")]

    def test_two_panes_have_the_name(self):
        second = self.window("cleo"); self.call("ada", self.first); self.call("ada", second)
        self.settings(lambda c: c["members"]["ada"].update(pane=self.first))        # the number doesn't decide either
        self.add(only=["ada"]); self.live(); self.round(200); got = self.round(130)
        self.assertIn(f"more than one claim: the session name ada is in {', '.join(sorted((self.first, second)))}. AEM types nothing", got[0])
        self.assertEqual(self.got_file(), []); self.assertIn("Not found: ada (more than one claim", self.live())
        self.tmux("kill-pane", "-t", second); self.round(200); self.round(200); self.assertIn(self.line("next"), self.got_file())

    def test_a_tmux_restart_stops_only_who_is_found_by_number(self):
        self.settings(lambda c: c["members"]["ada"].update(pane=self.first)); self.add(only=["ada"]); self.live(); self.tmux("kill-server"); time.sleep(0.3)
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "90", "-y", "30", "cat")
        while (new := self.window("ada")) != self.first: pass
        self.assertIn("tmux restarted, the panes of ada may", str(self.round(200))); self.round(200); self.assertEqual(self.got_file(), [])
        self.call("ada", new); self.round(200); self.round(200); self.assertEqual(self.got_file(), [self.line("next")])

    def test_it_moved_in_the_middle_of_a_round(self):
        self.call("ada", self.first); self.add(only=["ada"]); self.live(); real = loop.judge; second = self.window("cleo")
        def judge(db, *a): out = real(db, *a); self.call("cleo", self.first); self.call("ada", second); return out
        with mock.patch("loop.judge", judge): self.round(200)
        time.sleep(0.3); self.assertEqual(self.got_file(), []); self.assertEqual(self.lines(os.path.join(self.dir, "cleo.got")), ["/rename ada"])

    def test_its_name_went_away_in_the_middle_of_a_round(self):
        self.call("ada", self.first); self.add(only=["ada"]); self.live(); real = loop.judge
        def judge(db, *a): out = real(db, *a); self.call("zoe", self.first); return out
        with mock.patch("loop.judge", judge): self.round(200)                       # the round ends well
        self.assertEqual(self.got_file(), [])

    def test_who_asks_is_known_by_the_window(self):
        self.call("ada", self.first)
        with mock.patch.dict(os.environ, TMUX_PANE=self.first): self.assertEqual(eng.me(None), "ada")
        with mock.patch.dict(os.environ, TMUX_PANE="%999"): self.no("who are you", eng.me, None)


class Env(Names):
    def test_found_by_the_variable_and_the_commands_get_the_pane(self):
        pane = self.tool("-e", "ENG_MEMBER=ben"); self.ben(); self.assertEqual(self.where("ben"), pane)
        self.add(only=["ben"]); self.live(); self.round(200); self.round(200)
        self.assertEqual(set(self.lines(self.seen)), {pane}); self.assertEqual(self.lines(self.sent), [f"{pane} {loop.line('next', 'ben')}"])
        self.tmux("kill-pane", "-t", pane); new = self.tool("-e", "ENG_MEMBER=ben"); self.assertNotEqual(new, pane); self.assertEqual(self.where("ben"), new)

    def test_a_command_that_only_names_the_variable(self):
        self.tool(code="import time; time.sleep(60) # ENG_MEMBER=ben "); self.ben(); self.assertEqual(self.lost("ben"), "no pane has ENG_MEMBER=ben")

    def test_two_panes_or_none(self):
        self.ben(); self.add(only=["ben"]); self.live(); self.round(200)
        with eng.data() as db: self.assertEqual(loop.value(db, "states")["ben"]["why"], "no pane has ENG_MEMBER=ben")
        one, two = self.tool("-e", "ENG_MEMBER=ben"), self.tool("-e", "ENG_MEMBER=ben"); self.assertIn(f"ENG_MEMBER=ben is in {', '.join(sorted((one, two)))}", self.lost("ben"))
        self.round(200); self.round(200); self.assertEqual((self.lines(self.seen), self.lines(self.sent)), ([], []))
        with eng.data() as db: self.assertIn("ben gone", " ".join(eng.col(db, "SELECT text FROM notice WHERE types IS NULL")))
        self.tmux("kill-pane", "-t", two); self.round(200); self.round(200); self.assertEqual(self.lines(self.sent), [f"{one} {loop.line('next', 'ben')}"])

    def test_the_number_counts_only_until_the_variable_was_there(self):
        old = self.tool(); self.ben(pane=old); self.assertEqual(self.where("ben"), old); loop.one_round(); self.assertEqual(self.where("ben"), old)
        new = self.tool("-e", "ENG_MEMBER=ben"); self.assertEqual(self.where("ben"), new); loop.one_round(); self.tmux("kill-pane", "-t", new)
        self.assertEqual(self.lost("ben"), "no pane has ENG_MEMBER=ben"); eng.config("lead", json.dumps(eng.team())); self.assertEqual(self.where("ben"), old)

    def test_it_moved_in_the_middle_of_a_round(self):
        old = self.tool("-e", "ENG_MEMBER=ben"); self.ben(); self.add(only=["ben"]); self.live(); real, moved = loop.judge, []
        def judge(db, *a): out = real(db, *a); self.tmux("kill-pane", "-t", old); moved.append(self.tool("-e", "ENG_MEMBER=ben")); return out
        with mock.patch("loop.judge", judge): self.round()                # the round that would send
        self.assertEqual(self.lines(self.sent), []); self.round(200); self.assertEqual(self.lines(self.sent), [f"{moved[0]} {loop.line('next', 'ben')}"])

    def test_one_pane_with_the_signs_of_two(self):
        pane = self.window("ada", "-e", "ENG_MEMBER=ben"); self.call("ada", pane); self.ben()
        for who in ("ada", "ben"): self.assertEqual(self.lost(who), f"pane {pane} carries the signs of two members")

    def test_type_line_finds_the_pane_itself(self):
        run = lambda: subprocess.run([sys.executable, os.path.join(ROOT, "eng", "type_line.py"), "--dir", self.team, "--from", "ben"], input=loop.line("next", "ben"), capture_output=True, text=True, timeout=30)
        self.ben(); self.assertEqual((run().returncode, run().stdout), (4, "no pane has ENG_MEMBER=ben\n"))
        self.window("ben", "-e", "ENG_MEMBER=ben"); self.assertEqual(run().stdout, "typed\n"); self.until(lambda: self.lines(os.path.join(self.dir, "ben.got")) == [loop.line("next", "ben")])


class Apply(Names):
    def test_a_swap_without_numbers_and_the_titles(self):
        second = self.window("ben"); self.call("ada", self.first); self.call("ben", second); self.settings(lambda c: c["members"]["ben"].pop("out")); self.live()
        cfg = eng.team(); cfg["members"]["m1"], cfg["members"]["m2"] = cfg["members"].pop("ada"), cfg["members"].pop("ben")
        os.remove(os.path.join(self.team, "team.json")); eng.config(None, json.dumps(cfg))
        cfg["members"]["m1"]["name"], cfg["members"]["m2"]["name"] = "ben", "ada"
        out = shuffle.apply("lead", json.dumps(cfg)); self.assertNotIn("NOT FOUND", out)
        self.assertEqual((self.where("m1"), self.where("m2")), (self.first, second)); loop.one_round(); time.sleep(0.3)
        self.assertEqual((self.named()[self.first], self.named()[second]), ("ben", "ada")); self.assertEqual((self.where("m1"), self.where("m2")), (self.first, second))
        self.assertEqual([self.tmux("display-message", "-p", "-t", p, "#{window_name}") for p in (self.first, second)], ["ben", "ada"])
        loop.one_round()
        with eng.data() as db: self.assertEqual(loop.value(db, "pins"), {})
        self.call("zoe", self.first); self.assertIn("no pane has the session name ben", self.lost("m1"))      # nothing old decides later

    def test_apply_names_who_is_not_found(self):
        self.assertIn("NOT FOUND: ada: no pane has the session name ada", shuffle.apply("lead", json.dumps(eng.team())))


if __name__ == "__main__":
    unittest.main()
