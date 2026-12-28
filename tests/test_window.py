"""Typing into real tmux windows, on a tmux server of the test's own. The members in them are made up: fake_member.py."""
import json, os, subprocess, sys, time, unittest
from unittest import mock

from test_eng import Case, eng
import loop, window

FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_member.py")


class Windows(Case):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, HOME=self.dir); p.start(); self.addCleanup(p.stop)
        self.later = 0; real = time.time
        p = mock.patch("time.time", lambda: real() + self.later); p.start(); self.addCleanup(p.stop)
        self.addCleanup(self.tmux, "kill-server"); self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "90", "-y", "30", "cat")
        self.settings(lambda c: c["members"]["ada"].update(pane=self.window("ada")))

    def tmux(self, *a, server="own"):
        r = subprocess.run(["tmux", "-S", os.path.join(self.dir, server), *a], capture_output=True, text=True, timeout=20)
        return r.stdout.strip()

    def window(self, name, *env, server="own"):
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", *env, "-e", f"HOME={self.dir}", sys.executable, FAKE, name, server=server)
        self.until(lambda: "status" in self.tmux("capture-pane", "-p", "-t", pane, server=server)); return pane

    def settings(self, change):
        cfg = eng.team(); cfg["meta"]["tmux"] = os.path.join(self.dir, "own"); change(cfg); eng.config("lead", json.dumps(cfg))

    def until(self, f):
        end = time.monotonic() + 20
        while not f():
            self.assertLess(time.monotonic(), end, "nothing came"); time.sleep(0.05)

    def pane(self, who="ada"): return eng.team()["members"][who]["pane"]
    def how(self, text, who="ada"):
        with open(os.path.join(self.dir, who + ".how"), "w") as f: f.write(text)

    def got(self, who="ada"):
        """All lines that this member got, after it is idle again."""
        time.sleep(0.1); self.until(lambda: loop.look(eng.team()["members"][who], window.seats(eng.team()))["state"] == "idle")
        try:
            with open(os.path.join(self.dir, who + ".got")) as f: return f.read().splitlines()
        except FileNotFoundError: return []

    def round(self, later=0):
        """One round, so many seconds later. What is new for the lead."""
        self.later += later; loop.one_round()
        with eng.data() as db:
            new = [n["text"] for n in db.execute("SELECT * FROM notice WHERE types IS NULL AND told IS NULL AND member = 'ada' ORDER BY id")]
            db.execute("UPDATE notice SET told = 1 WHERE types IS NULL")
        return new

    def live(self): return loop.mode("lead", "live")
    def line(self, what): return loop.line(what, "ada")


class Live(Windows):
    def test_next(self):
        a = self.add(); self.assertIn("It types to ada. Not found: ben, cleo, dora. The way back: eng mode dry", self.live())
        self.round(60); self.assertEqual(self.got(), [])
        self.round(70); self.assertEqual(self.got(), [self.line("next")]); self.assertRegex(self.log(), f'TYPED to ada task {a}: "Run: python3 .* next --dir .* --from ada": idle for 2 min')
        self.assertNotIn("WOULD", self.log()); self.assertEqual([n["text"] for n in loop.wait("lead") if n["types"]], [])
        words = self.got()[0].split()[1:]; out = subprocess.run(words, capture_output=True, text=True, cwd="/").stdout       # what it typed works anywhere
        self.assertIn(f"YOUR TASK\nTask {a} ", out)

    def log(self):
        with open(os.path.join(self.team, "loop.log")) as f: return f.read()

    def test_dry_and_off_type_nothing_and_the_way_back_is_one_command(self):
        self.add(); self.round(200); self.assertEqual(self.got(), []); self.assertIn("WOULD type to ada", self.log())
        self.live(); self.assertIn("the loop is dry", loop.mode("lead", "dry")); self.round(200); self.assertEqual(self.got(), [])
        loop.mode("lead", "off"); self.round(200); self.assertEqual(self.got(), [])
        self.live(); self.round(); self.assertEqual(self.got(), [self.line("next")])       # the control: it would have come

    def test_a_switch_in_the_middle_of_a_round_counts(self):
        self.add(); self.live(); real = loop.judge
        def judge(db, *a): out = real(db, *a); loop.value(db, "mode", "dry"); return out
        with mock.patch("loop.judge", judge): self.round(200)
        self.assertEqual(self.got(), [])

    def test_save_clear_next(self):
        self.settings(lambda c: c["members"]["ada"].update(context=150_000)); a = self.add(); self.gets("ada", a); self.live()
        self.tmux("send-keys", "-t", self.pane(), "work", "Enter"); self.assertEqual(self.got(), ["work"]); self.round(130)
        self.assertEqual(self.got()[1:], [self.line("save")])                              # save comes before next
        self.later = 0; loop.save("ada", self.file); self.round(); self.assertEqual(self.got()[2:], ["/clear"])
        self.round(130); self.assertEqual(self.got()[3:], [self.line("next")])             # the same idle time, but another session
        self.assertIn(f"Your context was cleared. Read your handoff first: {self.file}\nYOUR TASK", eng.next_task("ada"))
        self.assertNotIn("handoff", eng.next_task("ada")); self.round(); self.assertEqual(self.got()[4:], [])

    def test_no_clear_when_somebody_asked_after_the_save(self):
        self.live(); loop.save("ada", self.file); self.tmux("send-keys", "-t", self.pane(), "one more thing", "Enter"); self.got(); self.round()
        self.assertEqual(self.got(), ["one more thing"])
        loop.save("ada", self.file); self.round(); self.assertEqual(self.got(), ["one more thing", "/clear"])

    def test_a_text_in_the_input_line_stays(self):
        self.settings(lambda c: c["members"]["ada"].update(pane=self.window("ada", "-e", "DRAFT=half a thought"))); self.add(); self.live()
        self.round(200); self.assertEqual(self.got(), []); self.assertIn("half a thought\n", self.tmux("capture-pane", "-p", "-t", self.pane()))
        self.assertRegex(self.round(301)[0], "^can't type: a text stands in its input line. It should get \"Run: ")
        self.assertEqual(self.round(200), [])

    def test_a_dialog_gets_nothing(self):
        self.how("dialog"); self.settings(lambda c: c["members"]["ada"].update(pane=self.dialog())); self.add(); self.live(); self.round(200)
        self.assertEqual(self.got(), []); self.assertIn("no input line", self.round(301)[0])

    def dialog(self):
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-e", f"HOME={self.dir}", sys.executable, FAKE, "ada")
        self.until(lambda: "2. No" in self.tmux("capture-pane", "-p", "-t", pane)); return pane

    def test_somebody_scrolls(self):
        self.tmux("copy-mode", "-t", self.pane()); self.assertIsNone(window.input_line(eng.team(), self.pane()))
        self.assertIn("no input line", window.type_line(eng.team(), self.pane(), "/clear"))
        self.tmux("send-keys", "-t", self.pane(), "-X", "cancel"); self.assertEqual(window.input_line(eng.team(), self.pane()), "")

    def test_a_mixed_text_is_not_sent(self):
        self.how("slip"); self.assertIn("doesn't stand there", window.type_line(eng.team(), self.pane(), "/clear")); self.assertEqual(self.got(), [])

    def test_a_long_line_that_wraps(self):
        text = "Run: " + "abc def " * 30; self.assertIsNone(window.type_line(eng.team(), self.pane(), text)); self.assertEqual(self.got(), [text])

    def test_nothing_comes_of_it(self):
        self.how("deaf"); a = self.add(); self.live(); self.assertEqual(self.round(200), [])
        self.assertEqual(self.round(290), []); self.assertRegex(self.round(20)[0], f"^typed at .*, and nothing came of it. It should get \"Run: ")
        self.assertEqual(self.round(300), []); self.assertEqual(self.task(a)["state"], "READY")

    def test_three_times_and_no_more(self):
        a = self.add(); self.gets("ada", a); self.live(); self.later = 5000
        for n in (1, 2, 3):
            self.assertNotIn("typed 3 times", str(self.round())); self.assertEqual(len(self.got()), n); self.later += 1000
        self.assertIn("typed 3 times, and it did nothing with eng since", str(self.round())); self.assertEqual(len(self.got()), 3)
        self.assertNotIn("typed 3 times", str(self.round(1000)))
        self.done("ada", a, "GREEN"); self.round(200); self.assertEqual(len(self.got()), 4)

    def test_a_member_that_began_to_work_meanwhile(self):
        self.add(); self.live(); real = loop.judge
        def judge(*a): self.tmux("send-keys", "-t", self.pane(), "hello", "Enter"); self.until(lambda: self.got() == ["hello"]); return real(*a)
        with mock.patch("loop.judge", judge): self.round(200)
        self.assertEqual(self.got(), ["hello"])

    def test_another_tool_is_the_leads(self):
        say = [sys.executable, "-c", "print('idle ? ?')"]; self.settings(lambda c: c["members"]["ada"].update(state=say)); self.add(); self.live()
        self.round(); self.assertIn("eng types only to Claude Code", self.round(130)[0]); self.assertEqual(self.tmux("capture-pane", "-p", "-t", self.pane()).count("Run"), 0)


class Seats(Windows):
    def test_the_same_pane_number_on_another_server(self):
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "90", "-y", "30", "cat", server="other"); self.addCleanup(self.tmux, "kill-server", server="other")
        while (other := self.window("ben", server="other")) != self.pane(): self.assertLess(int(other[1:]), int(self.pane()[1:]))
        self.add(); self.live(); os.environ["TMUX"] = os.path.join(self.dir, "other") + ",1,0"; self.addCleanup(os.environ.pop, "TMUX")
        self.round(200); self.assertEqual(self.got(), [self.line("next")]); self.assertFalse(os.path.exists(os.path.join(self.dir, "ben.got")))
        self.tmux("kill-window", "-t", self.pane()); self.assertEqual(loop.look({"pane": other}, window.seats(eng.team()))["state"], "gone")

    def test_a_session_that_a_member_started_itself(self):
        at = {11: ("%7", 1), 12: ("%7", 3), 13: (None, 0)}; os.makedirs(os.path.join(self.dir, ".claude/sessions"), exist_ok=True)
        for pid in at:
            with open(os.path.join(self.dir, f".claude/sessions/{pid}.json"), "w") as f: json.dump(dict(pid=pid, sessionId=f"s{pid}", status="idle", statusUpdatedAt=pid * 1000), f)
        self.assertEqual(loop.claude("%7", lambda pid: at.get(pid, (None, 0)))["session"], "s11")

    def test_no_tmux(self):
        self.settings(lambda c: c["meta"].update(tmux="/no/such/server"))
        self.assertIsNone(window.input_line(eng.team(), "%1")); self.assertEqual(loop.look({"pane": "%1"}, window.seats(eng.team()))["state"], "gone")
        with mock.patch.dict(os.environ, PATH="/no"): self.assertIsNone(window.tmux(eng.team(), "list-panes"))


class Rules(Windows):
    def test_save(self):
        self.no("not a member", loop.save, "lead", self.file); self.no("missing or empty", loop.save, "ada", "/no/file")
        out = loop.save("ada", ""); self.assertIn(f"{self.line('save')[5:]} --file FILE", out); self.assertIn("handoff-ada.md", out)
        os.utime(self.file, (1, 1)); self.no("older than 30 min", loop.save, "ada", self.file)

    def test_live_is_the_leads_and_only_plain_names_are_typed(self):
        self.no("only lead", loop.mode, "ada", "live")
        self.no("members.a b: a name can have only", self.settings, lambda c: c["members"].update({"a b": c["members"]["ada"]}))
        self.new_team("say yes"); self.no("can have only letters", loop.mode, "lead", "live"); self.assertEqual(eng.status()["loop"]["mode"], "dry")


if __name__ == "__main__":
    unittest.main()
