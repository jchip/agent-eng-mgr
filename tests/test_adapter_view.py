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
        for shown in ("Adapter · one · one.example", "connected · contact 7s ago", "claude sample-model · idle · 1,234 tokens",
                      "permitted: next, inbox"):
            self.assertIn(shown, view)
        for hidden in ("private-", "%987"):
            self.assertNotIn(hidden, view)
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
        for key in (b"a", b"L", b"M", b" ", b"p", b"\t"):
            self.assertIn("Unsupported here", self.draw(key), key)
        self.assertEqual((self.jumps, self.nav.layout, self.nav.pane), ([], "C", "Adapters"))
        self.draw(b"\x1b")
        self.open(0)
        self.draw(b"\r")
        self.assertEqual(self.jumps, [self.names[0]])
        self.jump = lambda who: False
        self.assertIn("No window in this session", self.draw(b"\r"))
        self.draw(b"q")
        self.assertTrue(self.quit)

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
            self.assertIn("unreadable", view)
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
            self.assertIn("unreadable", view)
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
        self.assertIn("uncertain", view)
        self.assertNotIn("private-", view)
        self.assertIn("disconnected", self.draw(now=self.now + 31))
        self.data["loop"]["process"]["state"] = "stopped"
        self.assertIn("stopped", self.draw())
        self.assertNotIn("120 tokens", self.draw())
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
