"""The full screen view of one adapter: a local one and two connectors, in isolated teams."""
import json
import os
import sys
import time
import unittest

from test_eng import Case, ROOT, eng
from store.state import value
from private_tmux import PrivateTmux
import dash
from views import adapter

LOCAL, ONE, TWO = ("adapter", "embedded"), ("adapter", "remote", "one"), ("adapter", "remote", "two")


class AdapterView(Case):
    def setUp(self):
        super().setUp()
        self.nav = dash.Navigation()
        self.jumps = []
        self.now = time.time()
        s = self.data = dash.snapshot()
        local, first, second = list(s["members"])[:3]
        self.names = local, first, second
        s["members"] = {who: [] for who in self.names}
        s["loop"] = dict(mode="live", beat=self.now)
        s["dead"] = []
        link = lambda connector, host: dict(connector=connector, host=host, presence="online", heard=self.now,
                                            state="idle", session="private-session-mark", open=[])
        s["remote"] = {first: link("one", "one.example"), second: link("two", "two.example")}
        secret = dict(pane="%987", pin="private-pin", token="private-token", transcript="private-text")
        s["states"] = {who: dict(secret, state="idle", session="private-local", model="sample-model", used=1234)
                       for who in self.names}
        for who in (first, second):     # a remote member's reading comes from its connector's session
            s["states"][who]["session"] = "private-session-mark"
        s["called"] = {who: who for who in self.names}
        s["adapters"]["members"][local].update(window=True, actions=["inbox"])
        s["adapters"]["members"][first]["actions"] = ["next", "inbox"]
        self.draw()

    def jump(self, who):
        self.jumps.append(who)
        return True

    def draw(self, keys=b"", width=120, height=30, now=None):
        self.quit = self.nav.keys(keys, self.jump)
        frame = dash.picture(self.data, width, height, now or self.now, self.nav)
        self.assertEqual(len(frame), height)
        self.assertEqual({dash.cells("".join(t for t, _ in row)) for row in frame}, {width})
        return dash.plain(frame)

    def open(self, index):
        self.draw(b"p")
        self.draw(b"\x1b[H" + b"\x1b[B" * index)
        return self.draw(b"\r")

    def test_each_adapter_opens_and_escape_keeps_selection_and_layout(self):
        local, first, second = self.names
        for index, key, shown in ((0, LOCAL, local), (1, ONE, first), (2, TWO, second)):
            with self.subTest(key=key):
                self.draw(b"a\x1b[B")
                member = self.nav.selected["Members"]
                view = self.open(index)
                self.assertEqual(self.nav.view.key, key)
                self.assertIn(shown, view)
                self.assertNotIn("Tasks", view)
                for other in set(self.names) - {shown}:
                    self.assertNotIn(other, view)
                team = self.draw(b"\x1b")
                self.assertIsNone(self.nav.view)
                self.assertIn("Tasks", team)
                self.assertEqual((self.nav.layout, self.nav.pane, self.nav.selected["Adapters"],
                                  self.nav.selected["Members"]), ("C", "Adapters", key, member))

    def test_identity_age_state_and_permitted_actions_without_private_fields(self):
        self.draw(b"p")
        view = self.draw(b"\x1b[H\x1b[B\r", now=self.now + 7)
        for shown in ("Adapter · one · one.example", "connected · contact 7s ago", "idle", "sample-model", "permitted: next, inbox"):
            self.assertIn(shown, view)
        details = self.draw(b" ")
        for shown in ("Member · ", "1,234 tokens", "Permitted   next, inbox"):
            self.assertIn(shown, details)
        for hidden in ("private-", "%987"):
            self.assertNotIn(hidden, view + details)
        self.draw(b"\x1b")
        self.assertIsNotNone(self.nav.view)     # the first Esc only closes the details
        self.draw(b"\x1b")
        view = self.open(0)
        self.assertIn("Adapter · embedded · this host", view)
        self.assertIn("permitted: window, inbox", view)
        for hidden in ("private-", "%987"):
            self.assertNotIn(hidden, view)

    def test_only_a_local_member_can_be_jumped_to_and_other_keys_are_refused(self):
        self.open(1)
        self.assertIn("Jump unsupported for a remote member", self.draw(b"\r"))
        self.assertIn("Jump unsupported for a remote member", self.draw(b"w"))
        for key in (b"b", b"L", b"M", b"j", b"p", b"x"):
            self.assertIn("Unsupported here", self.draw(key), key)
            self.assertEqual((self.nav.view.nav.layout, self.nav.view.nav.pane), ("C", "Members"), key)
        self.assertEqual((self.jumps, self.nav.layout, self.nav.pane), ([], "C", "Adapters"))
        self.draw(b"\x1b")
        self.open(0)
        self.draw(b"\r")
        self.draw(b" ")
        self.draw(b"\r")        # not from open details
        self.draw(b"w")
        self.draw(b"\x1b")
        self.assertEqual(self.jumps, [self.names[0]])
        self.data["adapters"]["members"][self.names[0]]["window"] = False
        self.assertNotIn("Enter/w", self.draw())
        self.assertIn("No window in this session", self.draw(b"\r"))
        self.assertEqual(self.jumps, [self.names[0]])
        self.data["adapters"]["members"][self.names[0]]["window"] = True
        self.draw()
        self.jump = lambda who: False
        self.assertIn("No window in this session", self.draw(b"\r"))
        self.draw(b"q")
        self.assertTrue(self.quit)

    def test_it_moves_marks_and_explains_like_the_team_view(self):
        """Ten members of one connector, in a view with room for a few."""
        self.open(1)
        link, reading = self.data["remote"][self.names[1]], self.data["states"][self.names[1]]
        del self.data["remote"][self.names[1]]
        names = [f"m{n:02}" for n in range(10)]
        for who in names:
            self.data["members"][who], self.data["called"][who] = [], f"Name {who}"
            self.data["remote"][who], self.data["states"][who] = dict(link), dict(reading)
        nav = self.nav.view.nav
        for keys, at in ((b"", 0), (b"\x1b[B", 1), (b"\x1b[F", 9), (b"\x1b[B", 9), (b"\x1b[A", 8), (b"\x1b[H", 0), (b"\x1b[6~", 4), (b"\x1b[5~", 0), (b"..", 8), (b"\t", 8)):
            view = self.draw(keys, height=8)
            self.assertEqual(nav.selected["Members"], names[at], keys)
            self.assertIn(f"{at + 1}/10", view)
            self.assertIn(f"Name {names[at]}", view)
        frame = dash.picture(self.data, 120, 8, self.now, self.nav)
        self.assertEqual([text.split()[2] for row in frame[3:-1] for text, colour in row if colour == "focus"], ["m08"])
        self.assertIn("Member · Name m08", self.draw(b" ", height=12))
        del self.data["remote"]["m08"]
        gone = self.draw(height=12)         # the details end with their member, and another one is marked
        self.assertNotIn("Name m08", gone)
        self.assertIsNone(nav.popup)
        self.assertEqual(nav.selected["Members"], "m00")
        self.assertEqual(self.jumps, [])

    def test_open_details_follow_the_newest_reading(self):
        self.open(1)
        self.assertIn("1,234 tokens", self.draw(b" "))
        self.assertEqual((self.draw(b"\r"), self.jumps), (self.draw(), []))
        self.data["remote"][self.names[1]].update(presence="offline")
        view = self.draw()
        self.assertIn("State   unreadable", view)
        self.assertNotIn("1,234 tokens", view)

    def test_the_pane_is_the_one_of_the_team_view(self):
        """Same cells for the same reading, apart from the task text that an adapter can't know. Borders need the same room."""
        local = self.names[0]
        for width, height, framed in ((120, 30, False), (150, 40, True), (150, 30, False), (70, 20, False)):
            self.nav = dash.Navigation()
            team = self.draw(b"a\x1b[H", width, height)
            view = self.open(0) and self.draw(width=width, height=height)
            self.assertEqual("╭" in view, framed)
            row = next(text for text in view.splitlines() if local in text)
            self.assertIn("idle", row)
            self.assertIn("🧠", row)
            self.assertIn("👥 Members", view)
            self.assertIn("👥 Members", team)
            self.assertNotRegex(view, r"\[[bd-z]\]|Tasks|Timers|Machines|layout|chat")

    def watch(self, *owners):
        """A wait for a log line for each of these members."""
        self.data["untils"] = {str(n): dict(id=n, task=70 + n, member=who, at=self.now, by=self.now + 600 + n, file="/private-log", matches=["private-match"], pos=0)
                               for n, who in enumerate(owners)}

    def test_timers_of_this_adapter_have_their_own_pane(self):
        local, first, second = self.names
        self.watch(first, second, first)
        view = self.open(1)
        nav = self.nav.view.nav
        for shown in ("[a] 👥 Members", "[c] ⏰ Timers", "Task #70", "Task #72", "Tab pane"):
            self.assertIn(shown, view)
        self.assertNotIn("Task #71", view)
        for key, pane in ((b"\t", "Timers"), (b"\t", "Members"), (b"c", "Timers"), (b"A", "Members"), (b"\x1b[Z", "Timers")):
            self.draw(key)
            self.assertEqual(nav.pane, pane)
        self.assertNotIn("Enter/w", self.draw(b"\r"))       # a timer has no window
        self.assertEqual((self.jumps, nav.hint), ([], ""))
        self.assertIn("2/2", self.draw(b"\x1b[B"))
        details = self.draw(b" ")
        self.assertIn("Deadline", details)
        self.assertNotIn("private-", details)
        self.watch(first)
        self.assertNotIn("Deadline", self.draw())           # the marked timer ended, and its details with it
        self.assertEqual((nav.popup, nav.pane, nav.selected["Timers"]), (None, "Timers", ("until", 0, 70)))
        for width, height in ((120, 6), (60, 5), (24, 4), (24, 3), (24, 2), (1, 1)):
            view = self.draw(width=width, height=height)
            if height > 1:
                self.assertIn("Monitor" if width > 24 else "Timers", view)

    def test_an_enter_for_a_timer_that_ended_goes_to_no_member(self):
        local = self.names[0]
        self.watch(local)
        self.open(0)
        nav = self.nav.view.nav
        self.draw(b"c")
        self.watch()
        for height in (30, 5, 4, 3, 2):
            view = self.draw(b"\r", height=height)
            self.assertNotIn("Timers", view)
            self.assertIn(local, view)
            self.assertNotIn("Enter/w", view)
        foot = self.draw(b" \x1b[B\r")
        self.assertIn("Tab pane  Timer gone · a Members", foot)
        self.assertNotIn("No rows", foot)
        self.assertEqual((self.jumps, nav.popup), ([], None))
        for key in (b"\t", b"a"):
            self.watch(local)
            self.draw(b"c")
            self.watch()
            self.draw()
            view = self.draw(key)
            self.assertIn("Enter/w", view)
            self.assertNotIn("Timer gone", view)
        self.draw(b"\r")
        self.assertEqual(self.jumps, [local])

    def test_a_repeated_enter_opens_but_does_not_jump(self):
        self.draw(b"p")
        self.draw(b"\x1b[H")
        self.draw(b"\r\r")
        self.assertIsNotNone(self.nav.view)
        self.assertEqual(self.jumps, [])

    def test_disconnect_stale_and_removal_show_no_old_readings(self):
        first = self.names[1]
        self.open(1)
        stale = self.draw(now=self.now + adapter.FRESH + 1)
        self.data["remote"][first].update(presence="offline")
        offline = self.draw()
        for view in (stale, offline):
            self.assertIn("disconnected", view)
            self.assertIn("unknown", view)
            self.assertIn("permitted: none", view)
            self.assertNotIn("idle", view)
            self.assertNotIn("sample-model", view)
        self.data["remote"][first].update(presence="lost", heard=None)
        self.assertIn("never connected · contact none", self.draw())
        self.assertIn("gone", self.draw())
        del self.data["remote"][first]
        self.assertIn("removed", self.draw())
        self.draw(b"\r\x1b[B")
        self.assertIn("Tasks", self.draw(b"\x1b"))

    def test_a_connector_without_a_running_loop_gives_no_readings_or_actions(self):
        self.open(1)
        self.data["loop"]["process"] = dict(state="stopped")
        view = self.draw()
        self.assertIn("connected · contact", view)
        self.assertIn("permitted: none", view)
        self.assertNotIn("sample-model", view)
        del self.data["loop"]["process"]
        self.data["states"][self.names[1]]["session"] = "an earlier session"
        self.assertNotIn("sample-model", self.draw())

    def test_an_online_connector_with_a_gone_assistant_stays_connected(self):
        self.data["remote"][self.names[1]]["state"] = "gone"
        self.assertIn("connected · contact", self.open(1))
        self.assertNotIn("disconnected", self.draw())

    def test_members_show_by_name_and_a_slow_round_is_not_stale(self):
        local = self.names[0]
        self.data["called"][local] = "Shown name"
        self.open(0)
        view = self.draw(now=self.now + 60)
        self.assertIn("Shown name", view)
        self.assertIn("connected · last round 1m ago", view)
        self.draw(b"\r")
        self.assertEqual(self.jumps, [local])

    def test_only_a_member_with_a_pane_is_offered_a_wake_or_window(self):
        found = adapter.facts(dict(members=dict(a=dict(send=["x"]), b=dict(pane="%1"), c=dict(send=["x"], pane="%2"))))
        self.assertEqual([(m["window"], m["actions"]) for m in found["members"].values()],
                         [(False, []), (True, ["inbox"]), (True, ["inbox"])])

    def test_a_stopped_or_late_loop_makes_the_embedded_readings_old(self):
        self.open(0)
        for change, state, now in ((dict(), "stale", self.now + 181),
                                   (dict(process=dict(state="stopped")), "stopped", self.now),
                                   (dict(mode="off"), "off", self.now),
                                   (dict(beat=None), "waiting for a round", self.now)):
            self.data["loop"] = {**dict(mode="live", beat=self.now), **change}
            view = self.draw(now=now)
            self.assertIn(state, view)
            self.assertIn("unknown", view)
            self.assertNotIn("idle", view)
            self.assertIn("permitted: window", view)
            self.assertNotIn("inbox", view)

    def test_layout_b_and_separate_member_selections_survive_resize(self):
        self.draw(b"lll")  # C, D, A, B
        self.assertEqual(self.nav.layout, "B")
        self.open(2)
        self.draw(width=23, height=3)
        self.draw(b"\x1b")
        self.assertEqual((self.nav.layout, self.nav.selected["Adapters"]), ("B", TWO))

    def test_service_snapshot_and_independent_connector_generations(self):
        local, first, second = self.names
        cfg = eng.team()
        cfg["remotes"] = {}
        for name, who in (("one", first), ("two", second)):
            cfg["members"][who].pop("pane", None)
            cfg["remotes"][name] = dict(host=name, members={who: ["next", "inbox"]})
        eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            value(db, "mode", "live")
            value(db, "beat", self.now)
            value(db, "embedded", dict(started=self.now, updated=self.now, state="connected",
                                       generation="private-generation", id="private-id"))
            value(db, "chat_wakes", {local: dict(status="uncertain")})
            rows = {local: dict(state="idle", used=120, since=self.now)}
            links = {}
            for name, who, epoch in (("one", first, 2), ("two", second, 7)):
                links[who] = dict(conn="private-connection", connector=name, session="private-session",
                                  state="idle", actions=["next"], at=self.now)
                rows[who] = dict(state="idle", since=self.now, used=1000, session="private-session",
                                 model=f"model-{name}", connector=name, epoch=epoch, pane="%987")
            value(db, "remote", dict(members=links, epochs={"one": 3, "two": 7}))
            value(db, "states", rows)
        self.data = dash.snapshot()
        self.data["loop"]["process"] = dict(state="running")
        view = self.open(0)
        self.assertIn("delivery uncertain", view)
        self.assertNotIn("private-", view)
        self.assertIn("disconnected", self.draw(now=self.now + 31))
        self.data["loop"]["process"]["state"] = "stopped"
        self.assertIn("stopped", self.draw())
        self.assertNotIn("120 tokens", self.draw(b" "))
        self.draw(b"\x1b")
        self.data["loop"]["process"]["state"] = "running"
        self.draw(b"\x1b")
        self.assertNotIn("model-one", self.open(1))
        self.draw(b"\x1b")
        view = self.open(2)
        self.assertIn("model-two", view)
        self.assertIn("permitted: next", view)
        for hidden in ("inbox", "private-", "%987", "model-one"):
            self.assertNotIn(hidden, view)
        self.assertIsNone(dash.member_window(second, switch=True))

    def test_resize_and_tiny_viewports(self):
        self.open(1)
        for width, height in ((120, 30), (40, 8), (20, 4), (10, 3), (5, 2), (1, 1), (200, 50)):
            view = self.draw(width=width, height=height)
            self.assertEqual(self.nav.view.key, ONE)
        self.assertIn(self.names[1], view)
        for height in range(1, 7):          # the connection and the selected member stay as long as there is room
            view = self.draw(width=60, height=height)
            self.assertEqual(self.names[1] in view, height > 1, height)
            self.assertEqual("connected" in view, height > 3, height)
        self.draw(b"\x1b")
        for width, height in ((30, 3), (20, 1), (1, 1)):
            self.draw(b"p", width, height)
            self.draw(b"\r", width, height)
            self.draw(b"\x1b", width, height)
            self.assertIsNone(self.nav.view)

    def test_the_team_view_is_unchanged_until_the_pane_is_asked_for(self):
        self.assertNotIn("Adapters", self.draw())
        self.assertNotIn("Adapters", dash.plain(dash.picture(self.data, 140, 36, self.now)))
        shown = self.draw(b"p")
        self.assertIn("[p] 🔌 Adapters", shown)
        self.assertIn("Enter open", shown)
        self.assertNotIn("Adapters", self.draw(b"a"))


class Terminal(Case):
    def test_private_tmux_opens_resizes_and_returns(self):
        server = PrivateTmux()
        self.addCleanup(server.close)

        def wait_for(*words):
            end = time.monotonic() + 8
            while True:
                frame = server.run("capture-pane", "-p", "-t", "test")
                if all(word in frame for word in words):
                    return frame
                self.assertLess(time.monotonic(), end, frame)
                time.sleep(0.05)
        server.run("new-session", "-d", "-s", "test", "-x", "90", "-y", "16",
                   sys.executable, os.path.join(ROOT, "eng", "eng.py"), "dash", "--dir", self.team)
        wait_for("Members")
        server.run("send-keys", "-t", "test", "p")
        wait_for("[p]", "embedded")
        server.run("send-keys", "-t", "test", "Enter")
        wait_for("Adapter · embedded", "Esc back")
        server.run("resize-window", "-t", "test", "-x", "40", "-y", "6")
        wait_for("Adapter · embedded", "Esc back")
        server.run("send-keys", "-t", "test", "Escape")
        wait_for("[p]", "C L")


if __name__ == "__main__":
    unittest.main()
