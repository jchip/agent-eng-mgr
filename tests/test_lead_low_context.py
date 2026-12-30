"""A lead with little context left gets one early warning, separate from the idle cache alert."""
from contextlib import redirect_stdout
import io
import shutil
import time
import unittest
from unittest.mock import patch

import test_codex_identity as codex
from test_eng import eng
import test_lead_cache_integration as cache
from test_codex_identity import ready
from test_window import Windows
import dash
import lead_wake
import loop
from engine import lead_low_context
from store.state import read, value

ONE, TWO = "%81", "%82"


class LowContext(cache.CacheIntegration):
    def setUp(self):
        super().setUp()
        self.now, self.sent, self.result = 1000, [], "sent"
        self.seen["context_left"] = 60

    def step(self, left=None, **seen):
        """One round of the lead step, with this reading. Returns the unread low context notices."""
        self.seen.update(seen, context_left=left)
        self.now += 15

        def send(cfg, who, seen, kind, expiry):
            self.sent.append((who, kind))
            return self.result
        with patch("time.time", return_value=self.now), patch.object(lead_wake, "_send_cache_line", send):
            lead_wake.LeadWake().step(eng.team(), None, self.now)
        return self.unread()

    def unread(self):
        with eng.data() as db:
            return [n["text"] for n in db.execute("SELECT * FROM notice WHERE key LIKE 'lead context %' AND told IS NULL")]

    def all(self):
        with eng.data() as db:
            return db.execute("SELECT count(*) FROM notice WHERE key LIKE 'lead context %'").fetchone()[0]

    def low(self):
        with eng.data() as db:
            return lead_wake.LeadWake.status(db, self.now)["low_context"]

    def read_all(self):
        with patch("time.time", return_value=self.now):
            found = lead_wake.LeadWake.read_notices("lead")
            lead_wake.LeadWake.mark_read(found)
        return [n["text"] for n in found]

    def test_the_first_reading_or_a_crossing_warns_at_the_limit(self):
        for readings, warned in (((21,), 0), ((20,), 1), ((0,), 1), ((60, 21, 20), 1), ((60, 3), 1)):
            with self.subTest(readings=readings):
                self.seen["pin"] = [*self.identity[:2], str(readings), *self.identity[3:]]
                self.assertEqual(self.step(90), [])
                self.seen["pin"] = [*self.identity[:2], str(readings) + "b", *self.identity[3:]]
                for left in readings:
                    texts = self.step(left, state="busy")
                self.assertEqual(len(texts), warned)
                if warned:
                    self.assertIn(f"lead: only {readings[-1]}% of the context is left", texts[0])

    def test_busy_is_told_at_once_and_woken_only_when_idle(self):
        self.assertEqual(len(self.step(18, state="busy")), 1)
        self.assertEqual(self.low(), {"lead": 18})
        for state in ("busy", "waiting", "unreadable"):
            self.step(18, state=state)
        self.assertEqual(self.sent, [])
        self.step(17, state="idle")
        self.assertEqual(self.sent, [("lead", "notice")])
        self.step(17)
        self.assertEqual(self.sent, [("lead", "notice")])
        self.assertIn("only 18%", self.read_all()[0])
        self.assertEqual((self.unread(), self.low()), ([], {"lead": 17}))

    def test_no_repeat_while_low_through_activity_gaps_and_restarts(self):
        self.step(20)
        self.read_all()
        for left, state in ((19, "busy"), (None, "busy"), (15, "idle"), (21, "idle"), (24, "busy"), (20, "idle"),
                            (None, "idle"), (12, "waiting"), (5, "busy"), (20, "idle")):
            self.assertEqual(self.step(left, state=state), [])     # each step reads the state from the database again
        real, self.seen = self.seen, {}
        with patch("lead_wake._observe", return_value=None):
            self.now += 15
            lead_wake._cache_step(eng.team(), self.now)
        self.seen = real
        self.assertEqual((self.step(18), self.all(), self.low()), ([], 1, {"lead": 18}))

    def test_recovery_retracts_and_the_next_fall_warns_again(self):
        self.assertEqual(len(self.step(20, state="busy")), 1)
        self.assertEqual(len(self.step(24)), 1)
        self.assertEqual((self.step(25), self.low()), ([], {}))
        self.assertEqual(self.read_all(), [])
        self.assertEqual(self.step(21), [])
        self.assertEqual((len(self.step(20)), self.all()), (1, 2))

    def test_another_session_or_pane_retracts_the_warning(self):
        other = [*self.identity[:2], "999", *self.identity[3:]]
        self.step(10, state="busy")
        self.assertEqual((self.step(None, pin=other), self.low()), ([], {}))          # nothing is known of the new one yet
        self.assertEqual(len(self.step(9)), 1)
        cfg = eng.team()
        cfg["meta"]["lead_panes"]["lead"] = TWO
        eng.write(cfg)
        self.assertEqual(self.low(), {})
        self.assertEqual(len(self.step(8, pin=[other[0], TWO, *other[2:]], pane=TWO)), 1)
        self.assertEqual(self.all(), 3)
        cfg["meta"]["lead"] = ["other"]
        cfg["meta"]["lead_panes"] = {"other": ONE}
        cfg["meta"]["lead_agents"] = {"other": "codex"}
        eng.write(cfg)
        self.assertEqual((self.step(70, pin=self.identity, pane=ONE), self.low()), ([], {}))

    def test_a_changed_or_removed_pane_retracts_without_a_new_reading(self):
        for panes in ({"lead": TWO}, {}):
            with self.subTest(panes=panes):
                cfg = eng.team()
                cfg["meta"]["lead_panes"] = {"lead": ONE}
                eng.write(cfg)
                self.assertEqual(len(self.step(10, state="busy")), 1)
                cfg["meta"]["lead_panes"] = panes
                eng.write(cfg)
                with patch("lead_wake._observe", return_value=None):
                    lead_wake._cache_step(eng.team(), self.now)
                self.assertEqual(self.unread(), [])
                with eng.data() as db:
                    self.assertFalse(read(db, lead_low_context.STATE))

    def test_missing_or_malformed_readings_never_warn(self):
        for left in (None, "10", 10.0, True, -1, 101):
            with self.subTest(left=left):
                self.assertEqual(self.step(left), [])
        self.assertEqual(self.step(None, used=900_000), [])
        self.assertEqual(self.step(5, state="waiting"), [])
        self.assertEqual((self.all(), self.low()), (0, {}))

    def test_only_live_mode_tracks_and_shows(self):
        with eng.data() as db:
            value(db, "mode", "dry")
            lead_low_context.track(db, eng.team(), {"lead": dict(self.seen, context_left=5)}, self.now)     # changed after the look
        self.assertEqual((self.unread(), self.step(5)), ([], []))
        with eng.data() as db:
            value(db, "mode", "live")
        self.assertEqual((len(self.step(5)), self.low()), (1, {"lead": 5}))
        with eng.data() as db:
            value(db, "mode", "off")
        self.assertEqual(self.low(), {})

    def test_each_lead_has_its_own_warning(self):
        cfg = eng.team()
        cfg["meta"].update(lead=["lead", "deputy"], lead_panes={"lead": ONE, "deputy": TWO},
                           lead_agents={"lead": "codex", "deputy": "agy"})
        eng.write(cfg)
        left = {"lead": 15, "deputy": 80}

        def observe(cfg, who, pane, seat, server):
            return dict(self.seen, pane=pane, pin=[self.pin, pane, *self.identity[2:]], state="busy", context_left=left[who])
        with patch("lead_wake._observe", observe):
            self.assertEqual([t.split(":")[0] for t in self.step(0)], ["lead"])
            left.update(lead=90, deputy=20)
            self.assertEqual([t.split(":")[0] for t in self.step(0)], ["deputy"])
            self.assertEqual(self.low(), {"deputy": 20})

    def test_the_cache_alert_still_comes_on_its_own(self):
        self.step(15)
        self.read_all()
        self.sent.clear()
        self.now += 1200
        self.step(15)
        self.assertEqual(self.sent, [("lead", "alert")])
        self.assertIn("cache is nearing expiry", self.read_all()[0])
        self.assertEqual(self.all(), 1)
        with eng.data() as db:
            self.assertFalse(read(db, "lead_compact_requests"))

    def test_status_and_dashboard_show_it_until_recovery(self):
        def shown():
            with patch("time.time", return_value=self.now):
                snapshot = dash.snapshot()
            return dash.plain(dash.picture(snapshot, 120, 40, self.now)), dash.lead_part(snapshot, self.now)[1]
        self.assertNotIn("context left. Save", shown()[0])
        self.step(18, state="busy")
        self.assertIn("lead has only 18% context left", shown()[0])
        self.read_all()
        self.assertEqual(shown()[1], "NEEDS THE LEAD")
        self.step(80)
        self.assertEqual(shown()[1], "Nothing needs the lead")


@unittest.skipUnless(shutil.which("cc") and shutil.which("tmux"), "needs cc and tmux")
class RealDelivery(codex.PlainCodex):
    def test_a_busy_lead_is_woken_once_it_is_idle(self):
        self.start(ready(state="Working", left=18), lead=True, prompt="")
        loop.one_round()
        loop.one_round()
        self.assertEqual((self.queued(), self.queued("typed")), ([], []))
        with eng.data() as db:
            self.assertEqual(lead_wake.LeadWake.status(db)["low_context"], {"lead": 18})
        self.write("echo", ready(left=17))
        self.tmux("send-keys", "-t", self.target, "x")
        self.until(lambda: self.seen()["state"] == "idle")
        loop.one_round()
        loop.one_round()
        line = f"{codex.A} (one) Run: {eng.command('notices', 'lead')}"
        self.assertEqual((self.queued(), self.queued("typed")), ([line], []))
        out = io.StringIO()
        with redirect_stdout(out):
            eng.main(["notices", "--from", "lead"])
        self.assertIn("only 18% of the context is left", out.getvalue())
        out = io.StringIO()
        loop.one_round()
        with redirect_stdout(out):
            eng.main(["notices", "--from", "lead"])
        self.assertNotIn("context is left", out.getvalue())
        self.assertEqual(self.queued(), [line])


# The base classes bring fixtures only. Their own tests run in their own files.
for case, base in ((LowContext, cache.CacheIntegration), (RealDelivery, codex.PlainCodex)):
    for name in dir(base):
        if name.startswith("test_"):
            setattr(case, name, None)
del case, base
