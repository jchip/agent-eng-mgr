"""Local connector snapshots, terminal navigation and a private jump target."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from test_window import TmuxCase
from agents import claude_probe, remote_display
from agents.remote_connector import Connector
from agents.remote_session import write
from cli.remote_dashboard import Screen
from views.dashboard_layout import plain


class Display(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).resolve()
        self.path = self.root / remote_display.FILE

    def test_the_snapshot_filters_local_state_and_never_sends_it_on_the_wire(self):
        display = remote_display.Snapshot({"host": "sample.example", "team": "Sample team"}, lambda data: write(self.path, data))
        agents = ("claude", "codex", "agy")
        drivers = {
            name: SimpleNamespace(actions=(), pid=10, adapter=SimpleNamespace(profile=SimpleNamespace(name=name)),
                                  look=lambda: dict(state="idle", session="private-session", model="sample-model",
                                                    effort="high", used=1234, percent=80, transcript="private-text",
                                                    token="private-token"))
            for name in agents
        }
        connector = Connector(self.root / "journal.json", drivers, dashboard=display)
        self.addCleanup(connector.close)
        sent = []
        connector.connect(sent.append)
        frame = self.path.read_text()
        for hidden in ("private-session", "private-text", "private-token"):
            self.assertNotIn(hidden, frame)
            self.assertNotIn(hidden, str(sent))
        self.assertNotIn("high", str(sent))
        self.assertNotIn("percent", str(sent))
        self.assertEqual(set(remote_display.read(self.root)["members"]), set(agents))
        connector._note("codex", "a" * 32, 1, "uncertain", "private-protocol")
        token = next(token for token, who in connector.workers.items() if who == "codex")
        connector.ask(token, "inbox", {})
        connector.beat()
        screen = Screen(self.root, False)
        text = plain(screen.lines(100, 15))
        for shown in ("Sample team", "sample.example", "sample-model (high)", "80% left", "delivery uncertain", "request pending", "PID 10"):
            self.assertIn(shown, text)
        self.assertNotIn("private-protocol", self.path.read_text())
        self.assertEqual(len(text.splitlines()), 6)     # no selection, keys or padding in a plain picture
        self.assertNotIn("close", text)
        self.assertEqual(len(screen.lines(100, 4)), 4)

    def test_selection_survives_refresh_and_unavailable_jump_only_updates_the_hint(self):
        members = {who: dict(assistant=who, state="idle", pid=10) for who in ("agy", "codex")}
        data = dict(version=1, updated=time.time() - 50, contact=time.time() - 80, state="connected", members=members)
        write(self.path, data)
        screen = Screen(self.root, True)
        with patch.object(remote_display, "target") as target:
            text = plain(screen.lines(80, 15))
            self.assertIn("snapshot stale", text)
            self.assertIn("central contact 1m ago", text)
            self.assertNotIn("Enter/w", text)
            self.assertFalse(screen.keys(b"\x1b[B"))
            self.assertEqual(screen.board.selected, "codex")
            members["claude"] = dict(assistant="claude", state="busy", pid=20)
            write(self.path, data)
            screen.lines(80, 15)
            self.assertEqual(screen.board.selected, "codex")
            self.assertFalse(screen.keys(b"\rx"))
            self.assertEqual(screen.board.nav.hint, "Jump unavailable")
            self.assertIn("Jump unavailable", plain(screen.lines(80, 15)))
            self.assertIn("PID   10", plain(screen.lines(80, 15)) + plain((screen.keys(b" "), screen.lines(80, 15))[1]))
            self.assertFalse(screen.keys(b"\x1b\x1b\x1b"))      # there is no screen to go back to
            self.assertIn("Unsupported", plain((screen.keys(b"p"), screen.lines(80, 15))[1]))
            self.assertTrue(screen.keys(b"q"))
            target.assert_not_called()

    def test_only_checked_fields_of_a_snapshot_are_shown(self):
        row = dict(assistant="claude", state="idle", pid="private-pid", terminal="private-terminal", pane="private-pane", model="private\x1bmodel")
        write(self.path, dict(version=1, updated=time.time(), state="connected", members=dict(ada=row)))
        screen = Screen(self.root, True)
        screen.lines(80, 20)
        screen.keys(b" ")
        text = plain(screen.lines(80, 20)) + plain(Screen(self.root, False).lines(80, 20))
        self.assertIn("Member · ada", text)
        self.assertNotIn("private", text)

    def test_no_snapshot_and_no_members_are_told(self):
        for interactive in (True, False):
            screen = Screen(self.root, interactive)
            for data, words in ((None, "waiting for snapshot"), (dict(version=1, updated=time.time(), state="connected", members={}), "connected")):
                write(self.path, data) if data else self.path.unlink(missing_ok=True)
                for width, height in ((80, 10), (20, 4), (3, 2), (1, 1)):
                    text = plain(screen.lines(width, height))
                    if width == 80:
                        self.assertIn(words, text)
                        self.assertIn("Members", text)
                if interactive:
                    self.assertFalse(screen.keys(b" \r\x1b[B\t"))

    def test_a_plain_picture_keeps_exact_tokens_beside_the_standard_columns(self):
        now = time.time()
        row = dict(assistant="codex", state="idle", model="sample-model", used=1234567, percent=80, pid=4321, terminal="tmux", pane="%17")
        none = dict(assistant="claude", state="idle", pid=4322)
        for age in (0, 50):                 # a stale picture says so, and keeps its last readings
            write(self.path, dict(version=1, updated=now - age, contact=now - age, state="connected", members=dict(ada=row, ben=none)))
            text = plain(Screen(self.root, False).lines(120, 15))
            ada, ben = (next(line for line in text.splitlines() if who in line) for who in ("ada", "ben"))
            self.assertIn("80% left", ada)
            self.assertTrue(ada.rstrip().endswith("1,234,567 tokens · tmux · %17 · PID 4321"), ada)
            self.assertTrue(ben.rstrip().endswith("PID 4322"), ben)
            self.assertNotIn("tokens", ben)
            self.assertEqual("snapshot stale" in text, bool(age))
        for width in range(20, 120):        # a piece is whole or not there
            ada = next(line for line in plain(Screen(self.root, False).lines(width, 15)).splitlines() if "ada" in line)
            self.assertEqual("1,2" in ada, "1,234,567 tokens" in ada, width)
            self.assertEqual("PID" in ada, "PID 4321" in ada, width)
        self.assertNotIn("1,234,567", plain(Screen(self.root, True).lines(120, 15)))       # there the details have it

    def test_the_focus_stays_when_the_last_timer_is_no_longer_shown(self):
        now = time.time()
        row = dict(assistant="claude", state="idle", pid=10, timer_end=now + 900)
        data = dict(version=1, updated=now, contact=now, state="connected", members=dict(ada=row))
        for change in (dict(members=dict(ada=dict(row, timer_end=now - 5))), dict(updated=now - 50), dict(state="disconnected")):
            with self.subTest(change=list(change)), patch.object(remote_display, "target", return_value=(Mock(), "%1")) as target:
                write(self.path, data)
                screen = Screen(self.root, True)
                screen.lines(80, 15)
                screen.keys(b"c")
                write(self.path, {**data, **change})
                self.assertIn("Tab pane  Timer gone · a Members", plain(screen.lines(80, 15)))
                target.reset_mock()
                self.assertFalse(screen.keys(b"\r"))
                target.assert_not_called()
                screen.keys(b"a")
                self.assertNotIn("Timer gone", plain(screen.lines(80, 15)))
        write(self.path, {**data, "members": {}})
        screen = Screen(self.root, True)
        self.assertIn("No rows", plain(screen.lines(80, 15)))       # without members there is no pane to go to

    def test_timers_of_a_current_snapshot_and_plain_size(self):
        now = time.time()
        row = dict(assistant="claude", state="idle", pid=10, timer_end=now + 900)
        data = dict(version=1, updated=now, contact=now, state="connected", members=dict(ada=row, ben=dict(row, timer_end=now - 5)))
        write(self.path, data)
        screen = Screen(self.root, True)
        text = plain(screen.lines(80, 15))
        self.assertIn("[c] ⏰ Timers", text)
        self.assertEqual(text.count("Timer "), 1)
        screen.keys(b"\t")
        with patch.object(remote_display, "target", return_value=(Mock(), "%1")) as target:
            self.assertFalse(screen.keys(b"\r"))
            target.assert_not_called()
            screen.keys(b"a\x1b[H")
            self.assertFalse(screen.keys(b"\r\rq"))      # one jump, whatever else was typed ahead
            target.assert_called_once()
            target.return_value[0].focus.assert_called_once()
            self.assertTrue(screen.keys(b"\x1bq"))
        for change, timers in ((dict(), True), (dict(state="disconnected"), False), (dict(updated=now - 50), False)):
            write(self.path, {**data, **change})
            self.assertEqual("Timers" in plain(screen.lines(80, 15)), timers, change)
            full = Screen(self.root, False).lines(80, 24)
            self.assertEqual(("Timers" in plain(full), len(full)), (timers, 7 if timers else 6 if change.get("updated") else 5))
            for height in range(1, 9):
                lines = Screen(self.root, False).lines(80, height)
                self.assertTrue(0 < len(lines) <= height)
                self.assertTrue(plain(lines).strip())

    def put(self, **names):
        """A current snapshot of these members. A name of None is that of an older connector."""
        now = time.time()
        rows = {who: dict(assistant="codex", state="idle", pid=10, timer_end=now + 900, **({} if name is None else dict(session_name=name)))
                for who, name in names.items()}
        write(self.path, dict(version=1, updated=now, contact=now, state="connected", members=rows))

    def test_a_renamed_session_shows_at_once_and_keeps_its_member(self):
        self.put(ada="first", ben=None)
        screen = Screen(self.root, True)
        text = plain(screen.lines(100, 20))
        self.assertEqual((text.count("first"), " ada " in text, " ben " in text), (2, False, True))      # Members and Timers
        screen.keys(b"a\x1b[H ")
        details = plain(screen.lines(100, 20))
        for shown in ("Member · first", "Member ID   ada"):
            self.assertIn(shown, details)
        self.put(ada="second", ben="first")     # the open details follow the member, not the name
        details = plain(screen.lines(100, 20))
        self.assertIn("Member · second", details)
        self.assertIn("Member ID   ada", details)
        screen.keys(b" ")
        self.assertEqual(screen.board.selected, "ada")
        with patch.object(remote_display, "target", return_value=(Mock(), "%1")) as target:
            screen.keys(b"\r")
            self.assertEqual(target.call_args.args[:2], (self.root, "ada"))
        self.put(ada=None, ben="first")         # the name is gone
        text = plain(screen.lines(100, 20))
        self.assertNotIn("second", text)
        self.assertIn(" ada ", text)
        self.assertNotIn("Member ID", plain((screen.keys(b" "), screen.lines(100, 20))[1]))
        self.assertEqual(screen.board.selected, "ada")

    def test_a_plain_picture_tells_the_member_ids_of_other_names(self):
        self.put(ada="first", ben=None)
        text = plain(Screen(self.root, False).lines(100, 20))
        self.assertIn("Member IDs: first is ada\n", text.replace(" \n", "\n"))
        self.put(ada=None, ben="ben")
        self.assertNotIn("Member IDs", plain(Screen(self.root, False).lines(100, 20)))

    def test_names_that_do_not_stand_for_one_member_are_not_used(self):
        for given, shown in ((dict(ada="same", ben="same", cy="own"), dict(cy="own")), (dict(ada="same", ben="SAME"), {}),
                             (dict(ada="ben", ben="other"), dict(ben="other")), (dict(ada="ben", ben="ada"), {}), (dict(ada="Ben", ben=None), {}),
                             (dict(ada="ada", ben="Ben"), dict(ben="Ben")), (dict(ada=None), {}),
                             *((dict(ada=bad), {}) for bad in ("", "two words", "a\x1b[2J", "x" * 41, "-x", 7, ["x"], "🌐", "x\n"))):
            with self.subTest(given=given):
                self.put(**given)
                members = {who: remote_display.member(row) for who, row in remote_display.read(self.root)["members"].items()}
                self.assertEqual(remote_display.names(members), shown)
                text = plain(Screen(self.root, True).lines(100, 20))
                for who in given:
                    self.assertIn(f" {shown.get(who, who)} ", text)
                screen = Screen(self.root, True)
                screen.lines(100, 20)
                screen.keys(b" ")
                self.assertEqual("Member ID" in plain(screen.lines(100, 20)), min(given) in shown)      # not for a name that fell back
        for state in ("gone", "unreadable", "other"):
            self.assertNotIn("session_name", remote_display.member(dict(state=state, session_name="first")))

    def test_the_connector_writes_the_name_at_once_and_only_to_the_display(self):
        seen = dict(state="idle", session="private-session", session_name="first")
        driver = SimpleNamespace(actions=(), pid=10, agent="codex", look=lambda: dict(seen))
        display = remote_display.Snapshot({"host": "sample.example", "team": "Sample"}, lambda data: write(self.path, data))
        connector = Connector(self.root / "journal.json", dict(ada=driver), dashboard=display)
        self.addCleanup(connector.close)
        sent = []
        connector.connect(sent.append)
        name = lambda: remote_display.read(self.root)["members"]["ada"].get("session_name")
        self.assertEqual(name(), "first")
        for change, saved in ((dict(session_name="second"), "second"), (dict(session_name="not plain"), None), (dict(session_name="third"), "third"),
                              (dict(state="gone"), None)):
            seen.update(change)
            connector.beat()
            self.assertEqual(name(), saved)
        seen.pop("session_name")
        seen.update(state="idle")
        connector.beat()
        self.assertIsNone(name())
        for hidden in ("first", "second", "third", "session_name"):
            self.assertNotIn(hidden, str(sent))
        self.assertEqual(set(connector.journal["members"]), {"ada"})

    NAMED = dict(state="idle", session_name="first", model="sample-model", used=1234, percent=80)
    MISSED = dict(state="unreadable")

    def observed(self, *readings, other=None):
        """[(saved row, screen text)] after each of these readings of ada by one connector. A callable changes something between two."""
        new = lambda: remote_display.Snapshot({"host": "sample.example", "team": "Sample"}, lambda data: write(self.path, data))
        driver, ben = (SimpleNamespace(agent="codex", pid=pid, pane=f"%{pid}", server=["1", "2"], birth=[1, 2],
                                       cfg={"meta": {"terminal": {"adapter": "tmux"}}}) for pid in (10, 11))
        display, seen = new(), []
        for reading in readings:
            if callable(reading):
                driver, display = reading(driver), new() if reading is self.restarted else display
                continue
            display.observe("ada", driver, reading)
            if other:
                display.observe("ben", ben, other)
            display.publish({})
            seen.append((remote_display.read(self.root)["members"]["ada"], plain(Screen(self.root, True).lines(100, 20))))
        return seen

    @staticmethod
    def restarted(driver): return driver

    def test_one_missed_reading_keeps_only_the_name(self):
        (_, good), (row, missed), (later, second), (_, back) = self.observed(self.NAMED, self.MISSED, self.MISSED, self.NAMED)
        for text in (good, missed, back):
            self.assertIn(" first ", text)
        self.assertEqual({key for key, value in row.items() if value}, {"assistant", "state", "pid", "last_session_name"})
        self.assertIn("unknown", missed)
        for old in ("sample-model", "80%", "1,234"):
            self.assertNotIn(old, missed)
        self.assertNotIn("last_session_name", later)        # only one reading
        self.assertNotIn("first", second)
        self.assertIn(" ada ", second)

    def test_a_kept_name_has_details_but_no_target(self):
        self.observed(self.NAMED, self.MISSED)
        screen = Screen(self.root, True)
        self.assertNotIn("Enter/w", plain(screen.lines(100, 20)))
        self.assertEqual(screen.board.selected, "ada")
        with patch.object(remote_display.terminal, "backend", side_effect=AssertionError("looked for a target")):
            self.assertFalse(screen.keys(b"\r"))
        self.assertEqual(screen.board.nav.hint, "Jump unavailable")
        screen.keys(b" ")
        self.assertIn("Member ID   ada", plain(screen.lines(100, 20)))

    def test_a_name_is_not_kept_over_a_change(self):
        other = lambda **change: lambda driver: SimpleNamespace(**{**vars(driver), **change})
        def same(**change):
            def changed(driver):
                vars(driver).update(change)
                return driver
            return changed
        for name, between in dict(removed=dict(state="idle"), invalid=dict(state="idle", session_name="not plain"), gone=dict(state="gone"),
                                  driver=other(), pid=same(pid=12), birth=same(birth=[3, 4]), restart=self.restarted).items():
            with self.subTest(name=name):
                row, text = self.observed(self.NAMED, between, self.MISSED)[-1]
                self.assertNotIn("last_session_name", row)
                self.assertNotIn("first", text)
        row, text = self.observed(self.NAMED, dict(state="gone"))[-1]
        self.assertNotIn("first", text + str(row))
        self.assertIn(" second ", self.observed(self.NAMED, self.MISSED, dict(self.NAMED, session_name="second"))[-1][1])

    def test_a_current_name_wins_over_a_kept_one(self):
        for other, shown in (("first", dict(ben="first")), ("FIRST", dict(ben="FIRST")), ("else", dict(ada="first", ben="else"))):
            with self.subTest(other=other):
                text = self.observed(self.NAMED, self.MISSED, other=dict(state="idle", session_name=other))[-1][1]
                members = {who: remote_display.member(row) for who, row in remote_display.read(self.root)["members"].items()}
                self.assertEqual(remote_display.names(members), shown)
                self.assertEqual(" ada " in text, "ada" not in shown)
        kept = dict(last_session_name="first")
        self.assertEqual(remote_display.names(dict(ada=kept, ben=kept)), {})
        self.assertEqual(remote_display.names(dict(ada=dict(last_session_name="ben"), ben={})), {})
        for state in ("idle", "busy", "gone"):      # a file can't bring it back for another state
            self.assertNotIn("last_session_name", remote_display.member(dict(kept, state=state)))
        self.assertNotIn("last_session_name", remote_display.member(dict(state="unreadable", last_session_name="not plain")))

    def test_an_unknown_version_or_symlink_is_not_read(self):
        write(self.path, {"version": 999})
        self.assertEqual(remote_display.read(self.root), {})
        self.path.unlink()
        file = self.root / "other"
        write(file, {"version": 1, "team": "sample"})
        self.path.symlink_to(file)
        self.assertEqual(remote_display.read(self.root), {})


class Jump(TmuxCase):
    def test_the_local_adapter_proves_the_viewer_target_and_process(self):
        current = self.tmux("display-message", "-p", "#{pane_id}")
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "cat")
        pid, server, start, session = self.tmux(
            "display-message", "-p", "-t", pane, "#{pane_pid} #{pid} #{start_time} #{session_id}").split()
        root = Path(self.dir)
        (root / "members.json").write_text(json.dumps({"member": dict(
            pid=int(pid), pane=pane, terminal=dict(adapter="tmux", socket=self.server.socket))}))
        member = dict(assistant="codex", state="idle", pane=pane, pid=int(pid), terminal="tmux",
                      pin=[server, start], birth=claude_probe.process_started(int(pid)))
        path = root / remote_display.FILE
        data = dict(version=1, updated=time.time(), members={"member": member})
        write(path, data)
        screen = Screen(root, True)
        with patch.dict(os.environ, TMUX=f"{self.server.socket},{server},{session[1:]}", TMUX_PANE=current):
            self.assertIn("Enter/w window", plain(screen.lines(80, 15)))
            member["pin"] = [server, "0"]
            write(path, data)
            self.assertFalse(screen.keys(b"\r"))
            self.assertEqual(screen.board.nav.hint, "Jump unavailable")
            self.assertEqual(self.tmux("display-message", "-p", "#{pane_id}"), current)
            member["pin"] = [server, start]
            write(path, data)
            self.assertFalse(screen.keys(b"w"))
            self.assertEqual(self.tmux("display-message", "-p", "#{pane_id}"), pane)
