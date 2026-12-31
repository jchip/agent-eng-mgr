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
        self.addCleanup(self.tmux, "kill-server"); self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "90", "-y", "30", "cat", check=True)
        self.settings(lambda c: [m.pop("pane", None) for m in c["members"].values()])          # they could be a test's own numbers
        self.settings(lambda c: c["members"]["ada"].update(pane=self.window("ada")))

    def tmux(self, *a, server="own", check=False):
        r = subprocess.run(["tmux", "-S", os.path.join(self.dir, server), *a], capture_output=True, text=True, timeout=20)
        if check and r.returncode:              # else each test waits 20 seconds for a window that never comes
            self.fail(f"tmux gives no private server: {r.stderr.strip()}")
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
            new = [n["text"] for n in db.execute(
                "SELECT * FROM notice WHERE types IS NULL AND told IS NULL AND (member = 'ada' OR (member IS NULL AND text LIKE '%ada %')) ORDER BY id")]
            db.execute("UPDATE notice SET told = 1 WHERE types IS NULL")
        return new

    def live(self): return loop.mode("lead", "live")
    def line(self, what): return loop.line(what, "ada")


class Live(Windows):
    def test_next(self):
        a = self.add(); self.assertIn("It types to ada. Not found: ben (no pane has the session name ben)", self.live())
        self.round(); self.assertEqual(self.got(), [self.line("next")]); self.assertRegex(self.log(), f'TYPED to ada task {a}: "Run: python3 .* next --dir .* --from ada": idle for 0 min, this task fits')
        self.round(130); self.assertEqual(self.got(), [self.line("next")])      # once
        self.assertNotIn("WOULD", self.log()); self.assertEqual([n["text"] for n in loop.wait("lead", hours=0) if n["types"]], [])
        words = self.got()[0].split()[1:]; out = subprocess.run(words, capture_output=True, text=True, cwd="/").stdout       # what it typed works anywhere
        self.assertIn(f"YOUR TASK\nTask {a} ", out)

    def log(self):
        with open(os.path.join(self.team, "loop.log")) as f: return f.read()

    def test_dry_never_calls_tmux_to_change_anything(self):
        self.settings(lambda c: c["members"]["ada"].update(context=1000)); self.add(); real, calls = window.tmux, []
        def tmux(cfg, *words): calls.append(words[0]); return real(cfg, *words)
        with mock.patch("window.tmux", tmux):
            loop.save("ada", self.file); self.round(200); self.round(200)
            self.assertLessEqual(set(calls), {"list-panes"}); self.assertIn("WOULD type to ada", self.log())
            self.live(); self.round(200)
        self.assertIn("send-keys", calls)                                                  # the control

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

    def sess(self, who="ada"):
        folder = os.path.join(self.dir, ".claude/sessions")
        for attempt in range(3):
            if attempt:
                time.sleep(0.05)
            for name in os.listdir(folder):
                if not name.endswith(".json"):  # The writer publishes .json.new by rename.
                    continue
                p = os.path.join(folder, name)
                try:
                    with open(p) as h: s = json.load(h)
                except FileNotFoundError:
                    continue
                if window.seats(eng.team())(s["pid"])[0] == self.pane(who): return p, s
        raise FileNotFoundError(f"no session for {who} in {folder}")

    def test_no_clear_after_queued_command_during_turn(self):
        self.live(); self.tmux("send-keys", "-t", self.pane(), "work", "Enter"); self.got(); loop.save("ada", self.file)
        time.sleep(0.2); _, s = self.sess(); iso = time.strftime("%Y-%m-%dT%H:%M:%S.999Z", time.gmtime(time.time()))
        with open(os.path.join(self.dir, f".claude/projects/x/{s['sessionId']}.jsonl"), "a") as f:
            f.write(json.dumps(dict(type="attachment", timestamp=iso, attachment=dict(type="queued_command", commandMode="prompt", prompt="wait, do X"))) + "\n")
            f.write(json.dumps(dict(type="assistant", timestamp=iso, message=dict(content=[], usage=dict(input_tokens=5)))) + "\n")
        self.round(3000)
        self.assertEqual(self.got(), ["work"])

    def test_no_clear_when_member_keeps_working_long_after_save(self):
        self.live(); self.tmux("send-keys", "-t", self.pane(), "work", "Enter"); self.got(); loop.save("ada", self.file)
        p, s = self.sess(); later = time.time() + 600
        iso = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(later))
        with open(os.path.join(self.dir, f".claude/projects/x/{s['sessionId']}.jsonl"), "a") as f:
            f.write(json.dumps(dict(type="assistant", timestamp=iso, message=dict(content=[], usage=dict(input_tokens=5)))) + "\n")
        s["statusUpdatedAt"] = int(later * 1000)
        with open(p, "w") as h: json.dump(s, h)
        self.round(605)
        self.assertEqual(self.got(), ["work"])

    def test_saved_handoff_is_used_up_on_clear(self):
        self.live(); self.tmux("send-keys", "-t", self.pane(), "work", "Enter"); self.got()
        old = self.sess()[1]["sessionId"]
        time.sleep(1.1); loop.save("ada", self.file)
        with eng.data() as db:
            loop.value(db, "saved", {**(loop.value(db, "saved") or {}), "ben": dict(at=time.time(), file=self.file)})
        self.round(); self.assertEqual(self.got(), ["work", "/clear"])
        with eng.data() as db:
            saved = loop.value(db, "saved") or {}
        self.assertNotIn("ada", saved); self.assertIn("ben", saved)
        p, s = self.sess(); s["sessionId"] = old; s["statusUpdatedAt"] = int((time.time() + 1) * 1000)
        with open(p, "w") as h: json.dump(s, h)
        self.round(5)
        self.assertEqual(self.got(), ["work", "/clear"])

    def test_after_a_clear_the_same_task_is_typed_again(self):
        a = self.add(); self.gets("ada", a); self.live(); self.later = 5000; self.round(); self.assertEqual(self.got(), [self.line("next")]); time.sleep(0.1)
        with eng.data() as db: loop.value(db, "saved", {"ada": dict(at=time.time() - self.later, file=self.file)})
        self.round(); self.assertEqual(self.got()[1:], ["/clear"]); self.later = 10000; self.round(); self.assertEqual(self.got()[2:], [self.line("next")])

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
        self.assertIn("no input line", window.type_line(eng.team(), self.pane(), self.line(loop.CLEAR)))
        self.tmux("send-keys", "-t", self.pane(), "-X", "cancel"); self.assertEqual(window.input_line(eng.team(), self.pane()), "")

    def test_a_mixed_text_is_not_sent(self):
        self.how("slip"); self.assertIn("doesn't stand there", window.type_line(eng.team(), self.pane(), self.line(loop.CLEAR))); self.assertEqual(self.got(), [])

    def test_a_long_line_that_wraps(self):
        with mock.patch("eng.folder", return_value=os.path.join(self.dir, "a" * 90)):
            text = self.line(loop.NEXT)
        self.assertGreater(len(text), 90)
        self.assertIsNone(window.type_line(eng.team(), self.pane(), text)); self.assertEqual(self.got(), [text])

    def test_nothing_comes_of_it(self):
        self.how("deaf"); a = self.add(); self.live(); self.assertEqual(self.round(200), [])
        self.assertEqual(self.round(290), []); self.assertRegex(self.round(20)[0], f"^typed at .*, and nothing came of it. It should get \"Run: ")
        self.assertEqual(self.round(300), []); self.assertEqual(self.task(a)["state"], "READY")

    def first_reminder(self):
        a = self.add()
        self.gets("ada", a)
        self.live()
        time.sleep(1.1)  # The stand-in's next idle episode needs a distinct whole-second timestamp.
        self.round(loop.TELL + 1)
        self.assertEqual(self.got(), [self.line("next")])
        return a

    def test_one_line_for_a_task_and_no_second(self):
        a = self.first_reminder()
        self.assertIn("not typed again, it came at", str(self.round(loop.TELL + 1)))
        self.assertEqual(self.round(loop.TELL + 1), [])
        self.assertEqual(eng.status()["idle_cache"]["ada"]["risk"], "warm")
        self.assertEqual(self.got(), [self.line("next")])
        self.done("ada", a); self.add(); self.round(200); self.assertEqual(len(self.got()), 2)       # another task

    def test_expired_idle_context_suppresses_second_reminder(self):
        a = self.first_reminder()
        notices = self.round(3600)  # The stand-in timestamps its transcript using the real clock.
        self.assertIn("Cache expired (observed)", str(notices))
        self.assertNotIn("not typed again", str(notices))
        self.assertEqual(self.round(loop.TELL + 1), [])
        self.assertEqual(self.got(), [self.line("next")])
        self.assertEqual(self.task(a)["state"], "RUNNING")

    def test_an_answered_question_wakes_the_member_once(self):
        a = self.add(); self.live(); self.round(200); self.assertEqual(len(self.got()), 1)
        eng.next_task("ada"); eng.report("ada", a, "QUESTION", "A or B?"); eng.answer("lead", a, "A")
        time.sleep(1.1); self.round(130); self.assertEqual(len(self.got()), 2)
        time.sleep(1.1); self.assertIn("not typed again", str(self.round(130)))
        self.round(400); self.assertEqual(len(self.got()), 2)

    def test_log_failure_after_typing_does_not_repeat_line(self):
        a = self.add(); self.gets("ada", a); self.live(); real = loop.log
        def bad(at, text):
            if text.startswith("TYPED"): raise OSError("No space left on device")
            real(at, text)
        self.later = 5000
        with mock.patch("loop.log", bad):
            for _ in range(3):
                try: self.round(200)
                except OSError: pass
                self.got()
        self.assertEqual(len(self.got()), 1)

    def test_clear_commits_handoff_before_enter_and_survives_log_failure(self):
        import sqlite3
        self.live(); self.tmux("send-keys", "-t", self.pane(), "work", "Enter"); self.got()
        time.sleep(1.1); loop.save("ada", self.file)
        seen_at_enter, real_tmux, real_log = [], window.tmux, loop.log
        def watch_tmux(cfg, *words):
            if words[:1] == ("send-keys",) and words[-1] == "Enter":
                db = sqlite3.connect(os.path.join(self.team, "eng.db"), timeout=0.5)
                try:
                    seen_at_enter.append((
                        db.execute("SELECT count(*) FROM notice WHERE types = 'clear' AND typed IS NOT NULL").fetchone()[0],
                        db.execute("SELECT text FROM message WHERE member = 'ada'").fetchall(),
                    ))
                finally:
                    db.close()
            return real_tmux(cfg, *words)
        def bad_log(at, text):
            if text.startswith("TYPED"): raise OSError("No space left on device")
            real_log(at, text)
        with mock.patch("window.tmux", watch_tmux), mock.patch("loop.log", bad_log):
            with self.assertRaises(OSError):
                self.round()
        self.assertEqual(self.got(), ["work", "/clear"])
        self.assertEqual(len(seen_at_enter), 1)
        self.assertEqual(seen_at_enter[0][0], 1)
        self.assertIn(self.file, str(seen_at_enter[0][1]))
        self.assertIn(f"Your context was cleared. Read your handoff first: {self.file}", eng.next_task("ada"))
        with eng.data() as db:
            self.assertNotIn("ada", loop.value(db, "saved") or {})

    def test_out_holds_against_a_line_that_is_about_to_be_typed(self):
        self.add(); self.live(); real = loop.judge
        def judge(db, *a):
            got = real(db, *a); cfg = eng.team(); cfg["members"]["ada"]["out"] = "stop"; eng.write(cfg); return got
        with mock.patch("loop.judge", judge): self.round(200)
        self.assertEqual(self.got(), []); self.assertIn("is back", eng.out("lead", "ada", "")); self.round(); self.assertEqual(self.got(), [self.line("next")])
        self.no("only lead", eng.out, "ada", "ada", "why"); self.no("not a member", eng.out, "lead", "zoe", "why")
        self.assertIn("is out", eng.out("lead", "ada", "rests")); self.assertEqual(eng.team()["members"]["ada"]["out"], "rests")

    def test_a_member_that_began_to_work_meanwhile(self):
        self.add(); self.live(); real = loop.judge
        def judge(*a): self.tmux("send-keys", "-t", self.pane(), "hello", "Enter"); self.until(lambda: self.got() == ["hello"]); return real(*a)
        with mock.patch("loop.judge", judge): self.round(200)
        self.assertEqual(self.got(), ["hello"])

    def test_another_tool_is_the_leads(self):
        say = [sys.executable, "-c", "print('idle ? ?')"]; self.settings(lambda c: c["members"]["ada"].update(state=say)); self.add(); self.live()
        told = self.round(); self.assertEqual(len(told), 1, told); self.assertIn("AEM types only to Claude Code", told[0])
        self.assertEqual(self.round(130), []); self.assertEqual(self.tmux("capture-pane", "-p", "-t", self.pane()).count("Run"), 0)

    def test_never_types_when_hold_question_or_done_arrives_mid_round(self):
        for kind in ("hold", "question", "done_running", "done"):
            a = self.add(); self.gets("ada", a); self.live(); real = loop.judge
            def judge(db, *args, kind=kind, a=a):
                got = real(db, *args)
                if kind == "hold": eng.put(db, a, state="WAITS", hold="stop now")
                elif kind == "question": eng.store(db, a, "QUESTION", "ada", "which?", ""); eng.put(db, a, state="WAITS")
                elif kind == "done_running": eng.store(db, a, "DONE", "ada", "finished", self.file)
                else: eng.put(db, a, state="DONE")
                return got
            with mock.patch("loop.judge", judge): self.round(200)
            self.assertEqual(self.got(), [], kind)
            if self.task(a)["state"] != "DONE":
                if self.task(a)["state"] == "RUNNING": self.edit(a, hold="clean")
                self.edit(a, state="DROPPED")
        b = self.add(); self.live(); real = loop.judge
        def taken(db, *args):
            got = real(db, *args); eng.start(db, eng.team(), eng.get(db, b), "ben"); return got
        with mock.patch("loop.judge", taken): self.round(200)
        self.assertEqual(self.got(), [], "taken")

    def test_act_refuses_without_session_or_with_bad_path(self):
        self.add(); self.live(); fixed = time.time() - 200
        with mock.patch("loop.look", lambda m, seat: dict(state="idle", since=fixed, used=0)):
            self.round(200)
        self.assertEqual(self.got(), [])
        self.new_team("has space")
        self.settings(lambda c: [m.pop("pane", None) for m in c["members"].values()])
        self.settings(lambda c: c["members"]["ada"].update(pane=self.window("ada2")))
        self.add()
        with eng.data() as db: loop.value(db, "mode", "live")
        got = self.round(200)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "ada2.got")))
        self.assertIn("path has unsupported characters", str(got))

    def test_never_types_into_payment_menu(self):
        rule = "─" * 40
        menu = f"\x1b[2J\x1b[H{rule}\r\n❯ 1. Switch to pay-as-you-go ($0.05)\r\n  2. Cancel\r\n{rule}\x1b[2;1H"
        keyfile = os.path.join(self.dir, "pay.keys")
        script = f"import sys, termios, tty; tty.setraw(0); sys.stdout.write({menu!r}); sys.stdout.flush()\ndata = sys.stdin.buffer.read(1); open({keyfile!r}, 'wb').write(data)"
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", sys.executable, "-c", script)
        self.until(lambda: "pay-as-you-go" in self.tmux("capture-pane", "-p", "-t", pane))
        self.assertEqual(window.type_line(eng.team(), pane, self.line(loop.CLEAR)), "a text stands in its input line")
        with self.assertRaises(TypeError):
            window.type_line(eng.team(), pane, "yes")
        say = [sys.executable, "-c", "print('idle 1000 1.0')"]
        self.settings(lambda c: c["members"]["ben"].update(pane=pane, state=say))
        self.add(only=["ben"]); self.live(); self.round(); self.round(200)
        self.settings(lambda c: c["members"]["ben"].pop("state"))
        self.round(200)
        self.assertFalse(os.path.exists(keyfile))

    def test_single_dash_is_not_an_input_rule(self):
        screen = "─ heading\n❯ \n─ footer\n"
        with mock.patch("window.tmux", side_effect=["1 0", screen]):
            self.assertIsNone(window.input_line(eng.team(), "%1"))

    def test_grey_suggestion_dim_variants(self):
        rule = "─" * 20
        for body in ("\x1b[2mTry this\x1b[0m", "\x1b[2mTry this\x1b[22m", "\x1b[2;37mTry this\x1b[0m"):
            screen = f"hi\n{rule}\n❯ {body}\n{rule}\n"
            with mock.patch("window.tmux", side_effect=["2 0", screen]):
                self.assertEqual(window.input_line(eng.team(), "%1"), "")
        screen = f"hi\n{rule}\n❯ \x1b[34m/clear\x1b[0m\n{rule}\n"
        with mock.patch("window.tmux", side_effect=["2 0", screen]):
            self.assertEqual(window.input_line(eng.team(), "%1"), "/clear")

    def test_coloured_draft_is_not_empty(self):
        rule = "─" * 20
        for body in ("\x1b[38;2;87;105;247m/compact\x1b[39m ", "\x1b[38;5;2m/compact\x1b[39m ",
                     "\x1b[38;5;153m/compact\x1b[39m ", "\x1b[48;2;1;2;3m/compact\x1b[49m",
                     "\x1b[48;5;2m/compact\x1b[49m", "\x1b[2mhint\x1b[0;34m/compact\x1b[0m"):
            screen = f"hi\n{rule}\n❯ {body}\n{rule}\n"
            with mock.patch("window.tmux", side_effect=["2 0", screen]):
                self.assertEqual(window.input_line(eng.team(), "%1"), "/compact", body)
        screen = f"hi\n{rule}\n❯ \x1b[38;2;87;105;247;2mhint\x1b[0m\n{rule}\n"
        with mock.patch("window.tmux", side_effect=["2 0", screen]):
            self.assertEqual(window.input_line(eng.team(), "%1"), "")
        for draft in ("\x1b[38;2;87;105;247m/compact\x1b[39m ", "\x1b[38;5;2m/compact\x1b[39m "):
            pane = self.window("ada", "-e", "DRAFT=" + draft)
            self.assertEqual(window.input_line(eng.team(), pane), "/compact")
            self.assertEqual(window.type_line(eng.team(), pane, self.line(loop.NEXT)), "a text stands in its input line")
            self.assertNotIn("Run: python3", self.tmux("capture-pane", "-p", "-t", pane))

    def test_tmux_restart_stops_typing_until_confirmed(self):
        self.settings(lambda c: c["members"]["ben"].update(pane=self.window("ben")))
        self.add(only=["ada"]); self.live()
        self.tmux("kill-server"); time.sleep(0.3)
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "90", "-y", "30", "cat")
        nb, na = self.window("ben", "-e", "CLAUDE_TOKENS=1000"), self.window("ada")
        self.tmux("send-keys", "-t", nb, "bens work", "Enter")
        self.until(lambda: os.path.exists(os.path.join(self.dir, "ben.got")) and loop.look({"pane": nb}, window.seats(eng.team()))["state"] == "idle")
        self.round(200)
        time.sleep(0.4)
        with open(os.path.join(self.dir, "ben.got")) as f: self.assertEqual(f.read().splitlines(), ["bens work"])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "ada.got")))
        with eng.data() as db:
            loop.value(db, "saved", {"ada": dict(at=time.time() - self.later, file=self.file)})
            notices = eng.col(db, "SELECT text FROM notice WHERE member IS NULL AND text LIKE '%tmux restarted%'")
        self.assertEqual(len(notices), 1)
        self.round(200)
        time.sleep(0.4)
        with open(os.path.join(self.dir, "ben.got")) as f: self.assertEqual(f.read().splitlines(), ["bens work"])
        self.no("tmux restarted", loop.mode, "lead", "live")
        self.settings(lambda c: (c["members"]["ada"].update(pane=na), c["members"]["ben"].update(pane=nb)))
        self.round(200)
        self.assertEqual(self.got("ben"), ["bens work"])
        self.assertEqual(self.got("ada"), [self.line("next")])

    def test_tmux_restart_mid_round_stops_act(self):
        self.add(only=["ada"]); self.live(); real = loop.judge
        def judge(*a):
            out = real(*a)
            self.tmux("kill-server"); time.sleep(0.3)
            self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "90", "-y", "30", "cat")
            self.window("ben")
            return out
        with mock.patch("loop.judge", judge):
            got = self.round(200)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "ben.got")))
        self.assertIn("tmux restarted", str(got))

    def test_other_members_named_session_in_pane_is_refused(self):
        self.add(only=["ada"]); self.live()
        p, s = self.sess()
        s["name"] = "ben"
        with open(p, "w") as h: json.dump(s, h)
        self.round(200); got = self.round(130)
        self.assertEqual(self.got(), [])
        self.assertIn(f"no pane has the session name ada, and {self.pane()} is ben's. AEM types nothing to it", got[0])

    def test_lead_named_session_in_pane_is_refused(self):
        self.add(only=["ada"]); self.live()
        p, s = self.sess()
        s["name"] = "lead"
        with open(p, "w") as h: json.dump(s, h)
        got = self.round(200)
        self.assertEqual(self.got(), [])
        self.assertIn("lead's session", got[0])

    def test_saved_handoff_never_clears_a_different_resumed_session(self):
        self.live()
        self.tmux("send-keys", "-t", self.pane(), "work", "Enter"); self.got()
        time.sleep(1.1); loop.save("ada", self.file)
        # Before eng clears S1, an older session S0 (asked earlier) is resumed in the pane.
        p, s = self.sess()
        old_id = "resumed-session-0"
        iso = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 3600))
        with open(os.path.join(self.dir, f".claude/projects/x/{old_id}.jsonl"), "w") as f:
            f.write(json.dumps(dict(type="user", timestamp=iso, message=dict(content="old task"))) + "\n")
            f.write(json.dumps(dict(type="assistant", timestamp=iso, message=dict(content=[], usage=dict(input_tokens=5)))) + "\n")
        s["sessionId"] = old_id; s["statusUpdatedAt"] = int(time.time() * 1000)
        with open(p, "w") as h: json.dump(s, h)
        self.round(10); time.sleep(0.3)
        self.assertEqual(self.got(), ["work"])

    def test_clear_rechecks_saved_and_asked_in_act(self):
        self.live()
        self.tmux("send-keys", "-t", self.pane(), "work", "Enter"); self.got()
        time.sleep(1.1); loop.save("ada", self.file)
        real = loop.judge
        def judge_then_drop_saved(db, *args):
            out = real(db, *args)
            loop.value(db, "saved", {})
            return out
        with mock.patch("loop.judge", judge_then_drop_saved):
            self.round(5)
        time.sleep(0.3)
        self.assertEqual(self.got(), ["work"])


class SessionFiles(Case):
    sess = Live.sess

    def setUp(self):
        super().setUp()
        folder = os.path.join(self.dir, ".claude/sessions")
        os.makedirs(folder)
        self.path = os.path.join(folder, "1.json")
        with open(self.path, "w") as f:
            json.dump({"pid": 1}, f)
        self.pane = lambda who: "%1"
        seats = mock.patch("window.seats", return_value=lambda pid: ("%1", 0))
        seats.start(); self.addCleanup(seats.stop)

    def test_skips_partial_session_before_complete_file(self):
        with open(self.path + ".new", "w") as f:
            f.write("{")
        with mock.patch("os.listdir", return_value=["1.json.new", "1.json"]):
            self.assertEqual(self.sess(), (self.path, {"pid": 1}))

    def test_rechecks_after_a_listed_session_disappears(self):
        with mock.patch("os.listdir", side_effect=[["2.json"], ["1.json"]]):
            self.assertEqual(self.sess(), (self.path, {"pid": 1}))

    def test_invalid_published_json_still_fails(self):
        with open(self.path, "w") as f:
            f.write("{")
        with self.assertRaises(json.JSONDecodeError):
            self.sess()

    def test_persistent_disappearance_still_fails(self):
        with mock.patch("os.listdir", return_value=["2.json"]), self.assertRaises(FileNotFoundError):
            self.sess()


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

    def test_the_server_of_the_window_that_eng_runs_in_does_not_count(self):
        new = ("-f", "/dev/null", "new-session", "-d", "-s"); self.tmux(*new, "wrong", "cat", server="other"); self.addCleanup(self.tmux, "kill-server", server="other")
        self.settings(lambda c: c["members"]["ada"].pop("pane")); cfg = eng.team(); del cfg["meta"]["tmux"]       # the default server, in the test's own folder
        window.tmux(cfg, *new, "right", "cat"); self.addCleanup(window.tmux, cfg, "kill-server")
        with mock.patch.dict(os.environ, TMUX=os.path.join(self.dir, "other") + ",1,0"): self.assertEqual(window.tmux(cfg, "list-sessions", "-F", "#S"), "right\n")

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
        self.no("members.a b: can have only", self.settings, lambda c: c["members"].update({"a b": c["members"]["ada"]}))
        self.new_team("say yes"); self.no("can have only letters", loop.mode, "lead", "live"); self.assertEqual(eng.status()["loop"]["mode"], "dry")

    def test_fixed_list_only_never_yes_or_free_text(self):
        for bad in ("yes", "y", "1", "/compact", "Run: rm -rf /", ""):
            with self.assertRaises(ValueError):
                loop.line(bad, "ada")
        with self.assertRaises(ValueError):
            loop.line("next", "bad id")
        cfg = eng.team(); cfg["members"]["ada"]["name"] = "yes;rm"
        with mock.patch("eng.team", return_value=cfg), self.assertRaises(ValueError):
            loop.line("rename", "ada")
        a = self.add("yes /clear do it now", done_when="say yes")
        self.live(); self.round(200)
        self.assertEqual(self.got(), [self.line("next")])
        self.assertNotIn("yes", self.got()[0]); self.assertNotIn("/clear", self.got()[0])

    def test_free_shell_member_gets_next_line_in_live_mode(self):
        a = self.add(); self.live()
        real = loop.claude
        def as_shell(pane, seat):
            s = real(pane, seat)
            return {**s, "state": "shell"} if s.get("state") == "idle" else s
        with mock.patch("loop.claude", as_shell):
            self.round(290)
        self.assertEqual(self.got(), [])
        with mock.patch("loop.claude", as_shell):
            self.round(20)
        self.assertEqual(self.got(), [self.line("next")])


if __name__ == "__main__":
    unittest.main()
