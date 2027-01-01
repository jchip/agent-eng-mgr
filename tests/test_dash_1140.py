"""The dashboard: what it shows, that every line fits, and that it can't disturb the loop. The windows here are
pseudo terminals: how a real terminal draws an emoji is not tested, only that each counts as two cells by Unicode."""
import fcntl, hashlib, json, os, pty, re, select, signal, sqlite3, struct, subprocess, sys, termios, time, unicodedata, unittest
from pathlib import Path
from unittest import mock

from test_eng import ROOT, Case, eng
from test_loop import Loop
import dash, loop
from views import dashboard_layout, dashboard_parts

SIZES = ((80, 24), (200, 50))


def text(lines): return ["".join(t for t, _ in row) for row in lines]


class Picture(Loop):
    def fill(self):
        """A busy team: a task of every kind, a machine in use, typed lines, titles with odd characters."""
        self.run_ = self.add("Repair the 🧪 parser 漢字 with a very long title " + "x" * 200, machines=["bench"]); self.gets("ada", self.run_)
        self.ask = self.add("Pick a format", kind="look"); self.gets("ben", self.ask)
        eng.report("ben", self.ask, "QUESTION", "Keep the old\nformat? ⚠️ 👨‍👩‍👧 é")
        self.ready = self.add("Write the guide")
        self.after = self.add("Publish it", after=[self.ready])
        self.held = self.add("Later work", hold="not this week")
        self.set("ada", "busy", 125, used=136000, quota=97, model="claude-opus-9")
        self.set("ben", "idle", 7200, used=1000, quota=3)
        with eng.data() as db:
            loop.value(db, "beat", self.now - 20); loop.value(db, "mode", "live")
            loop.value(db, "states", {w: self.states[eng.team()["members"][w]["pane"]] for w in ("ada", "ben")})
            for i, (what, who) in enumerate((("next", "ada"), ("clear", "ben"))):
                db.execute("INSERT INTO notice (at, mark, key, member, task, text, helper, types, typed) VALUES (?,'ACT',?,?,?,?,'',?,?)",
                           (self.now, f"k{i}", who, self.run_, f"line {i}", what, self.now + i))

    def draw(self, w, h, at=0): return dash.picture(dash.snapshot(), w, h, self.now + at)

    def test_running_member_age_does_not_start_before_the_task(self):
        a = self.add("new work", only=["ada"])
        old_idle = self.now - 20 * 60
        with eng.data() as db:
            loop.value(db, "states", {"ada": {"state": "idle", "since": old_idle, "used": 0}})
        self.gets("ada", a)
        self.now += 9
        snap = dash.snapshot()
        self.assertEqual(snap["states"]["ada"]["since"], old_idle)
        picture = "\n".join(text(self.draw(200, 40)))
        self.assertRegex(picture, rf"🔶 ada +🟢 working +9s .*#{a} new work")
        self.now += loop.REMIND - 9
        picture = "\n".join(text(self.draw(200, 40)))
        self.assertRegex(picture, rf"🔶 ada +⏳ waiting +2m .*idle with task {a}")

    def test_keyboard_footer_follows_panes_with_rows(self):
        s, nav = dash.snapshot(), dash.Navigation()
        def footer(width=80): return text(dash.picture(s, width, 24, self.now, nav))[-1].strip()

        self.assertTrue(footer().startswith("Tab pane"))
        s["machines"] = {}
        with self.subTest(panes=1):
            hint = footer()
            self.assertIn("Tab off (only one pane has rows)", hint)
            self.assertIn("Arrows move", hint)
            self.assertIn("Space details", hint)
            self.assertIn("Enter/w window", footer(100))
        nav.keys(b" ")
        for word in ("Space", "Esc", "close", "↑↓", "scroll"):
            self.assertIn(word, footer())
        self.assertNotIn("Enter", footer())
        nav.keys(b"\x1b")
        s.update(members={}, leads={})
        self.assertEqual(footer(), "No rows")

    def test_all_parts_at_both_sizes(self):
        self.fill()
        running = mock.patch("eng.supervisor.observe", return_value={"state": "running", "pid": 1}); running.start(); self.addCleanup(running.stop)
        for w, h in SIZES:
            got = text(self.draw(w, h)); all_ = "\n".join(got)
            with self.subTest(size=(w, h), picture=all_):
                self.assertIn("🚀 live", got[0]); self.assertIn("next: now", got[0]); self.assertIn("📁", got[0])
                self.assertIn("🔥 NEEDS THE LEAD  1", got[1])
                self.assertRegex(got[2], rf"❓ #{self.ask} ben 0s unread Keep the old format\? ")
                self.assertRegex(all_, rf"🔶 ada +(opus-9 )?🟢 working +2m 🧠 136k 🔋 97% #{self.run_} Repair")
                self.assertRegex(all_, r"🔶 ben +⏳ waiting +2h00 🧠   1k 🆘  3% ")
                self.assertRegex(all_, rf"🏃 #{self.run_} +P\d ")
                self.assertRegex(all_, rf"📥 #{self.ready} +P\d Write the guide")
                self.assertRegex(all_, rf"🔗 #{self.after} +P\d depends on task {self.ready} · Publish it")
                self.assertRegex(all_, rf"🧊 #{self.held} +P\d Later work \(not this week\)")
                self.assertRegex(all_, rf"🔒 bench 👤 ada task {self.run_}")
                self.assertLess(all_.index("clear ben"), all_.index("next ada"))        # newest first
        self.assertIn("🔶 ada opus-9 🟢 working", re.sub(" +", " ", all_))      # the last picture is the wide one

    def test_dependency_labels_in_tasks_status_and_blockers(self):
        first = self.add("Sample prerequisite", only=["ada"])
        second = self.add("Other prerequisite", only=["ben"])
        single = self.add("Single dependency", after=[first])
        multiple = self.add("Multiple dependencies", after=[first, second])
        self.gets("ada", first)
        self.gets("ben", second)

        singular = f"depends on task {first}"
        plural = f"depends on tasks {first}, {second}"
        status = eng.status()
        reasons = {task["id"]: task["why"] for task in status["tasks"]}
        self.assertEqual((reasons[single], reasons[multiple]), (singular, plural))
        plain = eng.screen(status)
        self.assertIn(f"Single dependency ({singular})", plain)
        self.assertIn(f"Multiple dependencies ({plural})", plain)
        picture = "\n".join(text(self.draw(200, 50)))
        self.assertRegex(picture, rf"🔗 #{single} +P[0-9] {singular} · Single dependency")
        self.assertRegex(picture, rf"🔗 #{multiple} +P[0-9] {plural} · Multiple dependencies")
        self.refused("dora", multiple, plural)

        self.done("ada", first)
        reasons = {task["id"]: task["why"] for task in eng.status()["tasks"]}
        self.assertEqual(reasons[single], "")
        self.assertEqual(reasons[multiple], f"depends on task {second}")

    def test_every_line_has_the_width_at_any_size(self):
        self.fill(); s = dash.snapshot()
        for w in (1, 2, 5, 12, 20, 40, 59, 60, 79, 80, 81, 99, 100, 129, 130, 131, 200, 317):
            for h in (1, 2, 3, 4, 7, 10, 24, 35, 36, 37, 50, 90):
                got = text(dash.picture(s, w, h, self.now))
                self.assertEqual((len(got), {dash.cells(x) for x in got}), (h, {w}), (w, h))
        self.assertEqual({dash.cells(x) for x in text(dash.picture(s, 200, 50, self.now))}, {200})

    def test_columns_and_frames_stand_below_each_other(self):
        self.fill(); got = text(self.draw(200, 50))
        def cell(line, sign): return {dash.cells(line[:m.start()]) for m in re.finditer(sign, line)}
        body = [x for x in got if "🧠" in x]
        self.assertGreaterEqual(len(body), 2)
        for sign in "🧠│": self.assertEqual(len({tuple(sorted(cell(x, sign))[:2]) for x in body}), 1, sign)     # the left part
        small = [x for x in text(self.draw(80, 24)) if "🧠" in x]
        self.assertEqual(len({tuple(cell(x, "🧠")) for x in small}), 1)

    def test_each_sign_takes_two_cells(self):
        source = "\n".join(Path(module.__file__).read_text(encoding="utf-8")
                           for module in (dash, dashboard_layout, dashboard_parts))
        signs = {c for c in source if unicodedata.category(c) == "So" and c not in "─│╭╮╰╯"}
        self.assertGreater(len(signs), 30)
        self.assertEqual([c for c in signs if unicodedata.east_asian_width(c) != "W"], [])
        self.assertNotIn("\ufe0f", source)

    def test_cut(self):
        self.assertEqual(dash.cut("abcdef", 4), "abc…"); self.assertEqual(dash.cut("ab", 4), "ab  ")
        self.assertEqual(dash.cut("🧪🧪🧪", 4), "🧪… "); self.assertEqual(dash.cut("abc", 0), "")
        self.assertEqual(dash.cut("a\x1b[31m\tb\u200d\ufe0f", 9), "a[31m b  ")

    def test_reds_and_what_is_no_call_for_the_lead(self):
        a, b = self.add(), self.add(); self.gets("ada", a); self.gets("ben", b)
        self.assertIn("🎉 Nothing needs the lead", text(self.draw(80, 24))[1])
        eng.report("ada", a, "RED", "suite 1 failed", self.file, keep=True)
        self.assertIn("suite 1 failed", text(self.draw(80, 24))[2])
        eng.report("ada", a, "GREEN", "good again")
        self.assertIn("Nothing needs", text(self.draw(80, 24))[1])
        eng.report("ben", b, "RED", "no way", self.file)
        got = "\n".join(text(self.draw(200, 50))); self.assertRegex(got, rf"🚨 #{b} ben 0s unread no way"); self.assertIn("🚨 1 red", got)
        eng.answer("lead", b, "try again"); self.assertIn("Nothing needs", text(self.draw(80, 24))[1])

    def test_a_long_group_leaves_a_row_for_the_others(self):
        self.assertEqual(dash.share([9, 0, 1, 5], 5), [2, 0, 1, 2]); self.assertEqual(dash.share([1, 1], 9), [1, 1])
        self.fill()
        for i in range(30): self.add(f"more {i}")
        got = "\n".join(text(self.draw(80, 24)))
        for sign, no in (("🏃", self.run_), ("📥", self.ready), ("🔗", self.after), ("🧊", self.held)): self.assertIn(f"{sign} #{no} ", got)

    def test_done_today_only(self):
        a, b = self.add("old one"), self.add("new one"); self.gets("ada", a); self.done("ada", a); self.done("ada", b)
        with eng.data() as db: db.execute("UPDATE task SET changed = ? WHERE id = ?", (self.now - 2 * 86400, a))
        got = "\n".join(text(self.draw(200, 50))); self.assertIn("✅ 1 done today", got); self.assertIn("new one", got); self.assertNotIn("old one", got)

    def test_the_model_comes_from_the_last_answer(self):
        file = Path(self.dir, "tr.jsonl")
        file.write_text("\n".join(json.dumps({"type": "assistant", "timestamp": f"2026-01-01T00:0{i}:00.000Z", "message": {"model": m, "content": [], "usage": {"input_tokens": 4}}}) for i, m in enumerate(("claude-a-1", "claude-b-2", "<synthetic>"))))
        self.assertEqual(loop.last_step(file)["model"], "claude-b-2")

    def test_a_dead_loop_is_at_the_top(self):
        with eng.data() as db: loop.value(db, "beat", self.now - 900)
        got = text(self.draw(80, 24)); self.assertIn("💀 stopped", got[0]); self.assertIn("💀 WARNING: no round of the loop for 15 min", got[2])

    def test_it_only_reads(self):
        self.fill()
        with eng.data() as db: loop.value(db, "idle_ok", {"ada": dict(since=1, until=2, why="over")})     # status() would tidy this up
        def sums():
            return [hashlib.sha256(Path(self.team, f).read_bytes()).digest() for f in ("eng.db", "machines.db")], sorted(os.listdir(self.team))
        before = sums(); self.draw(80, 24); self.assertEqual(sums(), before)

    def test_it_reads_while_a_round_holds_the_data(self):
        self.add("seen")
        with eng.data(): self.assertEqual([t["title"] for t in dash.snapshot()["tasks"]], ["seen"])

    def test_a_fault_is_shown_and_logged_once_and_goes_away(self):
        self.fill(); s = dash.Screen(logs=True)
        def log():
            try: return self.log().count("DASHBOARD ValueError: broken")
            except FileNotFoundError: return 0
        with mock.patch("dash.picture", side_effect=ValueError("broken")):
            for _ in range(3): got = text(s.lines(80, 24)); self.now += 1
        self.assertIn("💥 the dashboard: ValueError: broken", got[0]); self.assertEqual((len(got), log()), (24, 1))
        self.assertIn("🚀 live", text(s.lines(80, 24))[0])
        with mock.patch("dash.snapshot", side_effect=ValueError("broken")):
            self.now += 5; got = text(s.lines(80, 24)); self.assertIn("💥", got[0]); self.assertIn("ada", "\n".join(got))     # the old data stays
            self.now += 1; self.assertIn("💥", text(s.lines(80, 24))[0])                                                  # also between two reads
        self.assertEqual(log(), 2); self.now += 5; self.assertIn("🚀 live", text(s.lines(80, 24))[0])


class Repaint(Loop):
    def test_bursts_resize_clock_and_poll(self):
        from contextlib import nullcontext

        self.now = 100
        down, wheel = b"\x1b[B", b"\x1b[<65;2;3M"
        arrivals = [(100.005, down[:2]), (100.005, down[2:]), (100.005, down), (100.01, wheel),
                    (100.2, down), (100.2, down), (100.21, b" "), (102.2, b"q")]
        received, draws = [], []

        def poll(inputs, writing, errors, timeout):
            deadline = self.now + timeout
            if arrivals[0][0] <= deadline:
                self.now = max(self.now, arrivals[0][0])
                return [3], [], []
            self.now = deadline
            return [], [], []

        def picture(data, width, height, now, nav):
            draws.append(now)
            labels = ["tick" if now >= 101 else "clock", str(len(received)), data]
            return [dash.line([(label, "")], width) for label in labels[:height]]

        screen = dash.Screen(logs=False)
        def handle(data, jump):
            received.append(data)
            return data == b"q"

        with mock.patch("dash.sys") as terminal, mock.patch("dash.signal.signal"), \
             mock.patch("dash.window.dashboard_title", return_value=nullcontext()), \
             mock.patch("dash.keys_quiet", return_value=nullcontext()), mock.patch("dash.Screen", return_value=screen), \
             mock.patch("dash.os.get_terminal_size", side_effect=lambda fd: (5, 2 if self.now < 100.5 else 3)), \
             mock.patch("dash.os.read", side_effect=lambda *_: arrivals.pop(0)[1]), \
             mock.patch("dash.select.select", side_effect=poll), mock.patch.object(screen.nav, "keys", side_effect=handle), \
             mock.patch("dash.snapshot", side_effect=["a", "b"]), mock.patch("dash.picture", side_effect=picture):
            terminal.stdin.fileno.return_value = 3
            dash.watch()

        self.assertEqual(received, [down, down, wheel, down, down, b" ", b"q"])
        self.assertEqual(len(draws), 7)
        for first, second in ((draws[0], draws[1]), (draws[2], draws[3])):
            self.assertAlmostEqual(second - first, 1 / 30, places=3)
        start, end = "\x1b[?2026h", "\x1b[?2026l"
        frames = ["\x1b[2J\x1b[1;1Hclock\x1b[2;1H0    ", "\x1b[2;1H3    ", "\x1b[2;1H5    ", "\x1b[2;1H6    ",
                  "\x1b[2J\x1b[1;1Hclock\x1b[2;1H6    \x1b[3;1Ha    ", "\x1b[1;1Htick ", "\x1b[3;1Hb    "]
        expected = "\x1b[?1049h\x1b[?25l\x1b[?7l" + "".join(start + f + end for f in frames) + "\x1b[?7h\x1b[?25h\x1b[?1049l"
        output = "".join(call.args[0] for call in terminal.stdout.write.call_args_list)
        self.assertEqual(output.encode(), expected.encode())

    def test_unchanged_frame_emits_nothing_but_colour_change_repaints(self):
        rows = [[("same", "")], [("item", "green")]]
        self.assertEqual(dash.painted(rows, previous=rows), "")
        changed = [rows[0], [("item", "red")]]
        self.assertEqual(dash.painted(changed, previous=rows),
                         f"\x1b[?2026h\x1b[2;1H\x1b[{dash.COLOURS['red']}mitem\x1b[0m\x1b[?2026l")


class Windows(Case):
    """Real programs in a pseudo terminal."""
    def start(self, *a, size=(80, 24), tty_in=True):
        self.fd, end = pty.openpty(); self.addCleanup(os.close, self.fd); self.resize(size)
        self.before = termios.tcgetattr(self.fd)
        p = subprocess.Popen([sys.executable, os.path.join(ROOT, "eng", "eng.py"), *a, "--dir", self.team], stdin=end, stdout=end,
                             stderr=end, env={**os.environ, "TERM": "xterm-256color"}, start_new_session=True)
        os.close(end); self.addCleanup(p.wait, 20); self.addCleanup(lambda: p.poll() is None and p.terminate()); self.seen = b""
        return p

    def resize(self, size): fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", size[1], size[0], 0, 0))

    def until(self, f, why="nothing came"):
        end = time.monotonic() + 10
        while not f():
            self.assertLess(time.monotonic(), end, (why, self.seen[-1500:]))
            if select.select([self.fd], [], [], 0.05)[0]:
                try: self.seen += os.read(self.fd, 65536)
                except OSError: return

    def shows(self, what): self.until(lambda: what.encode() in self.seen, what)
    def beat(self):
        with eng.data() as db: return loop.value(db, "beat") or 0

    def restored(self, p):
        self.until(lambda: p.poll() is not None, "it doesn't end"); self.until(lambda: b"\x1b[?1049l" in self.seen)
        self.assertIn(b"\x1b[?25h", self.seen); self.assertEqual(termios.tcgetattr(self.fd)[3] & ~termios.PENDIN, self.before[3] & ~termios.PENDIN)   # macOS sets PENDIN itself

    def test_dash_draws_follows_a_resize_and_ends_with_q(self):
        self.add("Write the guide"); p = self.start("dash"); self.shows("Write the guide"); self.shows("\x1b[24;1H")
        self.assertNotIn(b"\x1b[25;1H", self.seen)
        self.resize((200, 50)); self.shows("\x1b[50;1H"); self.shows("╮")
        self.add("A new task"); self.shows("A new task")
        os.write(self.fd, b"q"); self.restored(p); self.assertEqual(p.returncode, 0)
        self.assertEqual(self.beat(), 0)                                        # it ran no round

    def test_run_shows_it_and_the_loop_beats(self):
        p = self.start("run"); self.shows("👥 Members"); self.until(self.beat)
        os.write(self.fd, b"q"); self.seen = b""; self.shows("🧪 dry"); self.assertIsNone(p.poll())     # q ends only eng dash
        os.killpg(p.pid, signal.SIGINT); self.restored(p)

    def test_interrupt_restores_the_terminal_during_finite_run(self):
        p = self.start("run", "--rounds", "2")
        self.shows("👥 Members"); self.until(self.beat)
        os.killpg(p.pid, signal.SIGINT); self.restored(p)
        self.assertEqual(p.returncode, 130)

    def test_the_picture_goes_when_the_loop_is_killed(self):
        def unlocked():
            with open(os.path.join(self.team, "loop.lock"), "a+b") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
                return True

        def stop():
            result = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), "run", "--stop",
                                     "--dir", self.team], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.until(unlocked)

        p = self.start("run")
        self.addCleanup(stop)
        self.shows("👥 Members"); p.kill(); self.restored(p)

    def test_the_loop_goes_on_without_its_dashboard(self):
        p = self.start("run", "--rounds", "2"); self.shows("👥 Members"); self.until(self.beat)
        child = subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True).stdout.split()
        self.assertEqual(len(child), 1); os.kill(int(child[0]), signal.SIGKILL); time.sleep(0.5); self.assertIsNone(p.poll())
        self.assertGreater(self.beat(), 0)

    def test_a_second_loop_still_says_why_not(self):
        with open(os.path.join(self.team, "loop.lock"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX); p = self.start("run"); self.shows("the loop of this team runs already"); self.until(lambda: p.poll() is not None)
        self.assertEqual(p.returncode, 1)

    def test_no_terminal_no_dashboard(self):
        def out(*a): return subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), *a, "--dir", self.team], capture_output=True, text=True, stdin=subprocess.DEVNULL, env={**os.environ, "COLUMNS": "80", "LINES": "24"}, timeout=30)
        self.assertEqual(out("run", "--rounds", "1").stdout, "")
        got = out("dash").stdout; self.assertIn("👥 Members", got); self.assertNotIn("\x1b", got)       # one picture as text


if __name__ == "__main__":
    unittest.main()
