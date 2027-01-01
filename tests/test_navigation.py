import os
import pty
import re
import select
import termios
import time
from unittest.mock import patch

from private_tmux import PrivateTmux
from test_eng import Case, eng
import test_dash_1140
from test_dashboard_views import selected_row
import dash
import loop


PAGE_UP = (b"\x1b[5~", b"\x15", b"<", b",")
PAGE_DOWN = (b"\x1b[6~", b"\x04", b">", b".")


class Navigation(Case):
    def setUp(self):
        super().setUp()
        self.screen = dash.Screen(False)

    def draw(self, keys=b"", width=80, height=24):
        self.screen.keys(keys)
        self.frame = frame = self.screen.lines(width, height)
        self.assertEqual(len(frame), height)
        self.assertEqual({dash.cells("".join(t for t, _ in r)) for r in frame}, {width})
        return dash.plain(frame)

    def test_focus_stays_on_title_and_row(self):
        for width, height in ((130, 36), (80, 24)):
            frame = self.screen.lines(width, height)
            focused = [text for row in frame for text, colour in row if colour == "focus" and text]
            self.assertEqual(len(focused), 2)
            self.assertIn("Members", focused[0])
            self.assertTrue(focused[1].startswith("🔶 lead 🧭 "), focused[1])

    def test_members_keep_their_assistant_and_full_status_in_details_across_resize(self):
        data = dash.snapshot()
        data["lead_context"] = {"lead": dict(agent="codex", state="busy")}
        data["states"]["ada"] = dict(agent="agy", state="idle")
        data["remote"] = {"ada": dict(host="sample.example", presence="online", connector="sample")}
        data["adapters"]["members"]["ben"]["assistant"] = None
        data["plain"].update(ada="free", ben="waits", cleo="works")
        rows = (
            (("lead", "lead"), "🌀 lead 🧭", "Codex", "🟢", "working"),
            ("ada", "✨ ada 🌐", "agy", "💤", "idle"),
            ("ben", "🤖 ben", "unknown", "⏳", "waiting"),
            ("cleo", "🔶 cleo", "Claude Code", "🟢", "working"),
        )
        with patch("dash.snapshot", return_value=data), patch("dash.member_window", return_value=None):
            for key, label, assistant, icon, word in rows:
                for width in (60, 59):
                    with self.subTest(key=key, width=width):
                        self.draw(width=width)
                        line = selected_row(self.frame)
                        self.assertTrue(line.startswith(label + " "), line)
                        self.assertIn(icon, line)
                        if width < 60:
                            self.assertNotIn(word, line)
                        else:
                            self.assertIn(f"{icon} {word}", line)
                        details = self.draw(b" ", width)
                        popup_key = self.screen.nav.popup.key
                        self.draw(b"\x1b", width)
                        self.assertEqual(popup_key, key)
                        self.assertIn(f"Agent   {assistant}", details)
                        self.assertIn(f"Status   {word}", details)
                        self.assertEqual(selected_row(self.frame), line)
                self.draw(b"\x1b[B")

    def test_window_shortcuts_use_selected_member(self):
        self.draw()
        self.draw(b"\x1b[B")
        member = next(iter(eng.team()["members"]))
        with patch("dash.member_window", return_value="location") as resolve:
            for key in (b"\r", b"\n", b"w"):
                with self.subTest(key=key):
                    resolve.reset_mock()
                    self.draw(key)
                    resolve.assert_called_once_with(member, switch=True)
                    self.assertIsNone(self.screen.nav.popup)
            resolve.reset_mock()
            self.draw(b"W")
            resolve.assert_not_called()
        self.assertIn("Space details  Enter/w window", self.draw().splitlines()[-1])

    def test_window_shortcuts_ignore_popup_and_other_panes(self):
        self.add("task")
        self.draw()
        with patch("dash.member_window", return_value="location") as resolve:
            opened = self.draw(b" ")
            resolve.assert_called_once_with(("lead", "lead"))
            popup = self.screen.nav.popup
            self.assertIsNotNone(popup)
            self.assertEqual(opened.count("Space/Esc close"), 2)
            resolve.reset_mock()
            for key in (b"\r", b"\n", b"w"):
                self.draw(key)
                self.assertIs(self.screen.nav.popup, popup)
            self.draw(b" \t")
            for pane in ("Tasks", "Machines"):
                self.assertEqual(self.screen.nav.pane, pane)
                for key in (b"\r", b"\n", b"w"):
                    self.assertNotIn("Enter/w window", self.draw(key).splitlines()[-1])
                    self.assertIsNone(self.screen.nav.popup)
                self.draw(b"\t")
            resolve.assert_not_called()

    def test_action_keys_and_space_in_empty_layout(self):
        self.new_team("empty", machines={})
        self.draw()
        with patch("dash.member_window") as resolve:
            self.assertIn("No rows", self.draw(b"LLL\r\nw "))
            self.assertIsNone(self.screen.nav.popup)
            self.assertIsNone(self.screen.nav.pane)
            resolve.assert_not_called()
            self.draw(b"L")
            self.assertEqual(self.screen.nav.pane, "Members")

    def test_leads_in_members_with_delivery_details(self):
        import json
        cfg = eng.team()
        cfg["meta"].update(lead=["lead", "backup"], lead_panes={"lead": "%9"})
        eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            loop.value(db, "lead_wake", dict(tries=2, pane="%9", blocked_why="open dialog"))
            loop.keep(db, [loop.notice("NOW", "pending", None, None, "pending", "lead")], time.time())
        view = self.draw()
        self.assertIn("lead", view)
        self.assertIn("backup", view)
        details = self.draw(b" ")
        for text in ("Lead · lead", "%9", "Unread   1", "Attempts   2", "open dialog"):
            self.assertIn(text, details)
        self.assertIn("Lead · backup", self.draw(b"\x1b\x1b[B "))
        self.assertNotIn("backup", eng.status()["members"])
        self.assertEqual(eng.status()["leads"], {"lead": "%9", "backup": None})
        self.assertIn("backup", eng.screen(eng.status()))

    def test_popup_scrolls_independently(self):
        self.add("long", done_when="start " + "segment " * 32 + "end")
        self.draw(width=36, height=10)
        first = self.draw(b"\t ", 36, 10)
        self.assertIn("start", first)
        self.assertNotIn("end", first)
        self.assertIn("end", self.draw(b"\x1b[F", 36, 10))
        self.assertIn("start", self.draw(b"\x1b[H", 36, 10))
        self.assertIn("long", self.draw(b"\x1b", 36, 10))

    def test_space_toggles_selected_details_and_resets_scroll(self):
        self.add("other row")
        self.add("selected row", done_when="detail start " + "segment " * 33 + "detail end")
        self.draw(width=38, height=8)
        focused = self.draw(b"\t\x1b[B", 38, 8)
        self.assertIn("Tasks", focused.splitlines()[0])
        self.assertIn("selected row", selected_row(self.frame))
        opened = self.draw(b" ", 38, 8)
        self.assertIn("detail start", opened)
        self.assertNotIn("detail end", opened)
        self.assertIn("detail end", self.draw(b"\x1b[F\r\nw", 38, 8))
        # The compact footer includes a clock.
        self.assertEqual(self.draw(b" ", 38, 8).splitlines()[:-1], focused.splitlines()[:-1])
        self.assertEqual(self.draw(b" ", 38, 8).splitlines()[:-1], opened.splitlines()[:-1])
        self.assertIn("Space/Esc close", opened)
        self.assertEqual(self.draw(b"\x1b", 38, 8).splitlines()[:-1], focused.splitlines()[:-1])

    def test_keys_scroll_and_retain_task_after_insert(self):
        for i in range(18):
            self.add(f"request {i}", done_when=f"result {i}")
        self.assertIn("Tab", self.draw())
        self.assertIn("request 17", self.draw(b"\t" + b"\x1b[B" * 20))
        self.assertIn("result 17", self.draw(b" "))
        self.add("first", priority=1)
        self.screen.read = 0
        self.assertIn("result 17", self.draw(width=160, height=40))
        self.assertNotIn("result 17", self.draw(b"\x1b", width=160, height=40))
        self.assertIn("result 16", self.draw(b"\x1b[A "))
        for size in ((1, 1), (16, 4), (38, 8), (130, 36)):
            self.draw(b"", *size)

    def test_motion_keys_move_selection_and_scroll_popup_on_long_task_list(self):
        nav = dash.Navigation()
        rows = dash.Rows([{"id": i} for i in range(1, 101)],
                         lambda task: dash.Row([("sample", "head")], task["id"], "sample task"))
        nav.bind([("", "Tasks", "", "", rows)])
        nav.page = 7
        for key, selected in ((b"\x1bOB", 2), (b"\x1b[6~", 9), (b"\x1b[1;5C", 10),
                              (b"\x1b[7~", 1), (b"\x1bOF", 100), (b"\x1b[5~", 93),
                              (b"\x1b[D", 92), (b"\x1b[2~", 92)):
            with self.subTest(key=key):
                self.assertFalse(nav.keys(key))
                self.assertEqual(nav.selected["Tasks"], selected)
        nav.keys(b" \x1b[6~\x1b[D")
        self.assertEqual(nav.scroll, 6)
        self.assertEqual(nav.popup.key, 92)
        self.assertEqual(nav.selected["Tasks"], 92)
        nav.keys(b"\x1b[1~")
        self.assertEqual(nav.scroll, 0)

    def test_page_aliases_in_every_pane_and_its_details(self):
        nav = dash.Navigation()
        rows = dash.Rows([{"id": i} for i in range(1, 51)],
                         lambda task: dash.Row([("sample", "head")], task["id"], "sample row", "details"))
        panes = ("Members", "Tasks", "Timers", "Machines", "Typed", "Plugins")
        nav.bind([("", pane, "", "", rows) for pane in panes])
        nav.page = 7
        for shortcut, pane in zip(b"abcdef", panes):
            for up, down in zip(PAGE_UP, PAGE_DOWN):
                with self.subTest(pane=pane, up=up, down=down):
                    nav.keys(bytes([shortcut]) + b"\x1b[H")
                    nav.keys(down)
                    self.assertEqual((nav.pane, nav.selected[pane]), (pane, 8))
                    nav.keys(up)
                    self.assertEqual(nav.selected[pane], 1)
                    nav.keys(b" " + down)
                    self.assertEqual((nav.popup.key, nav.scroll), (1, 7))
                    nav.keys(up)
                    self.assertEqual(nav.scroll, 0)
                    nav.keys(b"\x1b")
                    self.assertIsNone(nav.popup)
                    self.assertEqual((nav.pane, nav.selected[pane]), (pane, 1))

    def test_split_page_key_with_alias_and_escape(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        nav = dash.Navigation()
        rows = [dash.Row([("sample", "")], i, "row") for i in range(30)]
        nav.bind([("", "Tasks", "", "", rows)])
        nav.page = 5
        os.write(writer, b"6~.")
        nav.keys(dash._complete_keys(reader, b"b\x1b["))
        self.assertEqual(nav.selected["Tasks"], 10)
        nav.keys(b" ...")
        os.write(writer, b"5~,")
        nav.keys(dash._complete_keys(reader, b"\x1b["))
        self.assertEqual(nav.scroll, 5)
        nav.keys(dash._complete_keys(reader, b"\x1b"))
        self.assertIsNone(nav.popup)
        self.assertEqual((nav.pane, nav.selected["Tasks"]), ("Tasks", 10))

    def test_tab_cycles_nonempty_panes_across_refreshes(self):
        import json

        self.new_team("cycling", machines={})
        tab, back_tab = b"\t", b"\x1b[Z"

        def focus(pane, keys=b""):
            title = self.draw(keys, height=10).splitlines()[0]
            self.assertIn(pane, title)

        cfg = eng.team()

        def refresh(machines):
            cfg["machines"] = machines
            eng.config("lead", json.dumps(cfg))
            self.screen.read = 0

        focus("Members")
        focus("Members", tab)
        focus("Members", back_tab)

        refresh({"bench": {}})
        focus("Members")
        focus("Machines", tab)
        focus("Members", back_tab)

        self.add("example task")
        self.screen.read = 0
        focus("Members")
        focus("Tasks", tab)
        focus("Machines", tab)
        focus("Members", tab)
        focus("Machines", back_tab)
        focus("Tasks", back_tab)
        focus("Machines", tab)

        refresh({})
        focus("Members")
        focus("Tasks", back_tab)
        focus("Members", tab)

    def test_scroll_typed_beyond_sixty_and_restore_selection(self):
        with eng.data() as db:
            db.executemany("""INSERT INTO notice (at, mark, key, text, helper, types, typed)
                              VALUES (1, 'ACT', ?, ?, '', 'next', ?)""",
                           [(str(i), f"entry-{i:03}", i + 1) for i in range(95)])
        self.draw()
        self.assertIn("entry-094", self.draw(b"\t\t"))
        self.assertIn("entry-000", self.draw(b"\x1b[F"))
        self.assertIn("entry-000", self.draw(b"\r\n "))
        self.assertIsNotNone(self.screen.nav.popup)
        self.draw(b"\x1b")
        self.assertNotIn("entry-000", self.draw(b"\x1b[5~"))
        self.assertIn("entry-000", self.draw(b"\x1b[6~"))
        self.assertIn("entry-094", self.draw(b"\x1b[H"))
        self.draw(b"\x1b[B")
        self.assertIn("entry-093", self.draw(b"\t\x1b[Z "))

    def test_timer_and_monitor_details_do_not_modify_team(self):
        a = self.add("scan")
        self.gets("ada", a)
        when = time.strftime("%H:%M", time.localtime(time.time() + 900))
        eng.until("ada", a, self.file, ["ready"], when)
        b = self.add("resume")
        self.gets("ben", b)
        later = time.strftime("%H:%M", time.localtime(time.time() + 1800))
        with patch("loop.session_of", return_value={}):
            eng.later("ben", b, later, self.file)
        self.assertIn("Timers", self.draw())
        details = self.draw(b"\t\t\r\n ")
        for word in ("Monitor", "ada", when, "ready", "r.md"):
            self.assertIn(word, details)
        self.draw(b"\x1b")
        details = self.draw(b"\x1b[B ")
        for word in ("Schedule", "ben", later, "resume", "r.md"):
            self.assertIn(word, details)
        with eng.data() as db:
            self.assertIsNone(loop.value(db, "untils")[str(a)]["ended"])
            self.assertEqual(loop.value(db, "deferred")[str(b)]["prefer"], "ben")


class Terminal(Case):
    start = test_dash_1140.Windows.start
    resize = test_dash_1140.Windows.resize
    until = test_dash_1140.Windows.until
    restored = test_dash_1140.Windows.restored
    shows = test_dash_1140.Windows.shows
    beat = test_dash_1140.Windows.beat

    def test_request_arriving_between_rounds(self):
        p = self.start("run")
        self.until(self.beat)
        before = self.beat()
        with eng.data() as db:
            loop.value(db, "mode", "live")
        eng.main(["schedule", "add", "--from", "ada", "--message", "between rounds"])

        def delivered():
            with eng.data() as db:
                return eng.col(db, "SELECT text FROM message WHERE member='ada'")

        self.until(delivered)
        self.assertIn("between rounds", delivered()[0])
        self.assertEqual(self.beat(), before)
        p.terminate()
        self.restored(p)

    def test_navigation_in_both_terminals(self):
        self.add("short", done_when="inside detail")
        for command in ("dash", "run"):
            with self.subTest(command=command):
                p = self.start(command)
                self.shows("Tab")
                os.write(self.fd, b"\t ")
                self.shows("inside detail")
                self.seen = b""
                os.write(self.fd, b" ")
                self.shows("Tab")
                self.seen = b""
                os.write(self.fd, b" ")
                self.shows("inside detail")
                self.seen = b""
                os.write(self.fd, b"\x1b")
                self.shows("Tab")
                self.assertIsNone(p.poll())
                if command == "dash":
                    os.write(self.fd, b"q")
                else:
                    p.terminate()
                self.restored(p)

    def test_terminal_mode_preserves_control_bytes_and_restores_settings(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        with os.fdopen(slave, "rb", buffering=0) as terminal:
            before = termios.tcgetattr(slave)
            with dash.keys_quiet(terminal):
                keys = b"\x15\x04"
                os.write(master, keys)
                received = b""
                for _ in keys:
                    if select.select([slave], [], [], 0.25)[0]:
                        received += os.read(slave, len(keys) - len(received))
                    if received == keys:
                        break
                self.assertEqual(received, keys)
            after = termios.tcgetattr(slave)
            after[3] &= ~termios.PENDIN
            before[3] &= ~termios.PENDIN
            self.assertEqual(after, before)

    def test_page_aliases_are_read_as_keys_in_both_terminals(self):
        details = "\n".join(f"sample line {i:03}" for i in range(64))
        for i in range(50):
            self.add(f"Sample row {i:02}", done_when=details if i == 0 else "")

        def send(key, pattern):
            self.seen = b""
            os.write(self.fd, key)
            self.until(lambda: re.search(pattern, self.seen), (key, pattern))
            return re.search(pattern, self.seen)[0]

        for command in ("dash", "run"):
            with self.subTest(command=command):
                p = self.start(command)
                self.shows("Tab pane")
                send(b"b", rb"\b1/50\b")
                next_page = send(PAGE_DOWN[0], rb"\b[1-9][0-9]/50\b")
                send(PAGE_UP[0], rb"\b1/50\b")
                for up, down in zip(PAGE_UP[1:], PAGE_DOWN[1:]):
                    send(down, rb"\b" + next_page + rb"\b")
                    send(up, rb"\b1/50\b")

                start = send(b" ", rb"\b1-[0-9]+/[0-9]+\b")
                next_page = send(PAGE_DOWN[0], rb"\b[1-9][0-9]-[0-9]+/[0-9]+\b")
                send(PAGE_UP[0], rb"\b" + start + rb"\b")
                for up, down in zip(PAGE_UP[1:], PAGE_DOWN[1:]):
                    send(down, rb"\b" + next_page + rb"\b")
                    send(up, rb"\b" + start + rb"\b")
                send(b"\x1b", rb"Tab pane")
                self.assertIsNone(p.poll())
                if command == "dash":
                    os.write(self.fd, b"q")
                else:
                    p.terminate()
                self.restored(p)


class TmuxNavigation(Case):
    def setUp(self):
        super().setUp()
        self.server = PrivateTmux()
        self.addCleanup(self.server.close)

    def test_member_and_lead_windows_and_stale_targets(self):
        import json

        socket = self.server.socket
        def tmux(*args):
            return self.server.run(*args).strip()

        tmux("new-session", "-d", "-s", "home", "cat")
        here = tmux("display-message", "-p", "-t", "home:", "#{pane_id}")
        local = tmux("new-window", "-dP", "-F", "#{pane_id}", "-t", "home:", "-n", "worker", "cat")
        lead = tmux("new-window", "-dP", "-F", "#{pane_id}", "-t", "home:", "-n", "lead", "cat")
        tmux("new-session", "-d", "-s", "away", "cat")
        remote = tmux("new-window", "-dP", "-F", "#{pane_id}", "-t", "away:", "-n", "remote", "cat")
        pid, session = tmux("display-message", "-p", "-t", here, "#{pid} #{session_id}").split()
        cfg = eng.team()
        cfg["meta"].update(tmux=socket, lead_panes={"lead": lead})
        for member in cfg["members"].values():
            member.pop("pane", None)
        names = list(cfg["members"])
        cfg["members"][names[0]]["pane"] = local
        cfg["members"][names[1]]["pane"] = remote
        eng.config("lead", json.dumps(cfg))
        env = {"TMUX": f"{socket},{pid},{session[1:]}", "TMUX_PANE": here}
        with patch.dict(os.environ, env):
            screen = dash.Screen(False)
            screen.lines(100, 30)
            screen.keys(b"p")
            screen.lines(100, 30)
            screen.keys(b"\r")
            self.assertEqual(screen.nav.view.selected, names[0])
            screen.keys(b"\r")
            self.assertEqual(tmux("display-message", "-p", "-t", "home:", "#{pane_id}"), local)
            tmux("select-window", "-t", "home:0")
            for key, pane, location in ((names[0], local, "1 worker"), (("lead", "lead"), lead, "2 lead")):
                self.assertIn(f"home:{location} {pane}", dash.member_window(key))
                self.assertTrue(dash.member_window(key, switch=True))
                self.assertEqual(tmux("display-message", "-p", "-t", "home:", "#{pane_id}"), pane)
                tmux("select-window", "-t", "home:0")
            self.assertIn(f"away:1 remote {remote}", dash.member_window(names[1]))
            self.assertFalse(dash.member_window(names[1], switch=True))
            self.assertEqual(tmux("display-message", "-p", "-t", "home:", "#{pane_id}"), here)
            with patch("eng.team", return_value={**cfg, "meta": {**cfg["meta"], "lead": []}}):
                self.assertIsNone(dash.member_window(("lead", "lead"), switch=True))
            with eng.data() as db:
                loop.value(db, "tmux", ["0", "0"])
            screen.keys(b"w")
            self.assertEqual(screen.nav.view.nav.hint, "No window in this session")
            self.assertEqual(tmux("display-message", "-p", "-t", "home:", "#{pane_id}"), here)
            self.assertIsNone(dash.member_window(names[0], switch=True))
            self.assertIsNone(dash.member_window(("lead", "lead")))
            with eng.data() as db:
                loop.value(db, "tmux", dash.window.server(cfg))
            tmux("kill-window", "-t", local)
            self.assertIsNone(dash.member_window(names[0]))
            tmux("kill-window", "-t", lead)
            self.assertFalse(dash.member_window(("lead", "lead"), switch=True))
            self.assertEqual(tmux("display-message", "-p", "-t", "home:", "#{pane_id}"), here)
            self.assertFalse(tmux("capture-pane", "-p", "-t", remote))

    def test_detail_and_escape_on_private_server(self):
        import json
        import sys
        from test_eng import ROOT

        tmux = self.server.run

        def wait_for(text):
            end = time.monotonic() + 8
            while True:
                frame = tmux("capture-pane", "-p", "-t", "dash")
                if text in frame:
                    return
                self.assertLess(time.monotonic(), end, frame)
                time.sleep(0.05)

        self.add("first")
        self.add("second", done_when="popup marker")
        tmux("new-session", "-d", "-s", "dash", "-x", "100", "-y", "26",
             sys.executable, os.path.join(ROOT, "eng", "eng.py"), "dash", "--dir", self.team)
        local = tmux("new-window", "-dP", "-F", "#{pane_id}", "-t", "dash:", "-n", "worker", "cat").strip()
        lead = tmux("new-window", "-dP", "-F", "#{pane_id}", "-t", "dash:", "-n", "lead", "cat").strip()
        tmux("new-session", "-d", "-s", "other", "cat")
        remote = tmux("new-window", "-dP", "-F", "#{pane_id}", "-t", "other:", "-n", "remote", "cat").strip()
        cfg = eng.team()
        cfg["meta"].update(tmux=self.server.socket, lead_panes={"lead": lead})
        for m in cfg["members"].values():
            m.pop("pane", None)
        first, second = list(cfg["members"].values())[:2]
        first["pane"], second["pane"] = local, remote
        eng.config("lead", json.dumps(cfg))
        wait_for("Tab pane")
        tmux("send-keys", "-t", "dash", "Tab", "Down", "Enter", "C-j", "Space")
        wait_for("popup marker")
        tmux("send-keys", "-t", "dash", "Space")
        wait_for("Tab pane")
        tmux("send-keys", "-t", "dash", "w", "BTab", "Down", "Down", "Space")
        wait_for(f"other:1 remote {remote}")
        for key in ("Enter", "C-j", "w"):
            with self.subTest(key=key, target="other session"):
                tmux("send-keys", "-t", "dash", "Escape")
                wait_for("Enter/w window")
                tmux("send-keys", "-t", "dash", key)
                wait_for("No window in this session")
                self.assertNotEqual(tmux("display-message", "-p", "-t", "other:", "#{pane_id}").strip(), remote)
        tmux("send-keys", "-t", "dash", "Up", "Space", "Enter", "C-j", "w")
        wait_for(f"dash:1 worker {local}")
        tmux("send-keys", "-t", "dash", "Escape")
        wait_for("Enter/w window")
        for pane in (local, lead):
            if pane == lead:
                tmux("send-keys", "-t", "dash:0", "Up")
            for key in ("Enter", "C-j", "w"):
                with self.subTest(key=key, target=pane):
                    tmux("send-keys", "-t", "dash:0", key)
                    end = time.monotonic() + 5
                    while tmux("display-message", "-p", "-t", "dash:", "#{pane_id}").strip() != pane:
                        self.assertLess(time.monotonic(), end)
                        time.sleep(0.05)
                    self.assertFalse(tmux("capture-pane", "-p", "-t", pane).strip())
                    tmux("select-window", "-t", "dash:0")
        tmux("kill-window", "-t", lead)
        tmux("send-keys", "-t", "dash:0", "Enter")
        wait_for("No window in this session")
