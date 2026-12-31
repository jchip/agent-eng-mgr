"""The cache age starts at the last finished turn. Only real work allows another cache alert."""
import unittest
from unittest.mock import patch

from test_eng import eng
import test_lead_cache_integration as cache
import lead_wake
from domain.notice import notice
from store import loop_notices
from store.state import read

MIN = 60


class CacheAge(cache.CacheIntegration):
    minutes = 60

    def setUp(self):
        super().setUp()
        cfg = eng.team()
        cfg.setdefault("limits", {})["cache_minutes"] = {"lead": self.minutes}
        eng.write(cfg)
        self.now, self.sent, self.result = 100_000, [], "sent"
        self.seen["context_left"] = 60
        self.go()

    def go(self, minutes=0, state="idle", **seen):
        """One round of the lead step, so many minutes later. Returns what was sent in it."""
        self.now += minutes * MIN
        self.seen.update(seen, state=state)
        before = len(self.sent)

        def send(cfg, who, seen, kind, expiry):
            self.sent.append(kind)
            return self.result
        with patch("time.time", return_value=self.now), patch.object(lead_wake, "_send_cache_line", send):
            lead_wake.LeadWake().step(eng.team(), None, self.now)
        return self.sent[before:]

    def event(self, key="monitor 1"):
        with eng.data() as db:
            loop_notices.insert(db, self.now, notice("NOW", key, None, None, "a ticket changed", "lead"))

    def read(self):
        with patch("time.time", return_value=self.now):
            found = lead_wake.LeadWake.read_notices("lead")
            lead_wake.LeadWake.mark_read(found)
        return [n["key"].split(" ")[0] + " " + n["key"].split(" ")[1] for n in found]

    def unread(self):
        with eng.data() as db:
            return [n["key"] for n in db.execute("SELECT key FROM notice WHERE told IS NULL AND key LIKE 'lead cache %'")]

    def turn(self, minutes, **seen):
        self.assertEqual(self.go(.25, "busy"), [])
        return self.go(minutes, **seen)

    def alert_after(self, minutes):
        """Nothing until just before this many minutes, and one alert then."""
        self.assertEqual(self.go(minutes - 1), [])
        self.assertEqual(self.go(1), ["alert"])

    def alerted(self):
        self.alert_after(50)
        self.assertEqual(len(self.unread()), 1)

    def test_an_ordinary_wake_and_its_work_restart_the_age(self):
        self.go(43)
        self.event()
        self.assertEqual(self.go(), ["notice"])
        self.go(.25, "busy")
        self.assertEqual(self.read(), ["monitor 1"])
        self.assertEqual(self.go(5), [])                       # finished 48 minutes after the first look
        self.assertEqual(self.go(2), [])                       # the reported case: an alert two minutes later
        self.alert_after(48)

    def test_a_short_turn_that_no_round_saw_counts_from_the_wake(self):
        self.go(43)
        self.event()
        self.assertEqual(self.go(), ["notice"])
        self.read()
        self.assertEqual(self.go(.25), [])
        self.assertEqual(self.go(10), [])
        self.alert_after(39.75)

    def test_a_failed_wake_is_no_turn(self):
        self.go(43)
        self.event()
        for self.result in ("blocked", "uncertain"):
            self.assertEqual(self.go(), ["notice"])
        self.result = "sent"
        self.alert_after(7)

    def test_the_first_look_starts_the_age_and_a_restart_keeps_it(self):
        with eng.data() as db:
            start = read(db, "lead_cache_episodes")["lead"]["at"]
        self.assertEqual(start, self.now)
        with patch.object(lead_wake, "_observe", return_value=None):           # AEM starts again and cannot see the lead yet
            self.go(30)
        self.alert_after(20)
        self.assertEqual(self.go(5), [])

    def test_a_turn_while_aem_was_down_counts_when_it_is_seen(self):
        self.assertEqual(self.go(45, context_left=55), [])
        self.alert_after(50)

    def test_the_alert_does_not_cause_another_one(self):
        self.alerted()
        self.go(.25, "busy", context_left=59)
        self.assertEqual(self.read(), ["lead cache"])
        self.go(1, context_left=58)
        for _ in range(8):
            self.assertEqual(self.go(25), [])
        self.turn(3)                                            # the person or another wake
        self.alert_after(50)

    def test_the_alert_turn_still_renews_the_age(self):
        self.alerted()
        self.turn(2)
        with eng.data() as db:
            item = read(db, "lead_cache_episodes")["lead"]
        self.assertEqual((item["at"], item["alerted"]), (self.now, True))

    def test_new_events_read_after_the_alert_are_real_work(self):
        self.alerted()
        self.go(.25, "busy")
        self.event()
        self.assertEqual(sorted(self.read()), ["lead cache", "monitor 1"])
        self.go(5)
        self.alert_after(50)

    def test_items_that_are_only_still_open_keep_the_alert_quiet(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.done("ada", task, "QUESTION", "which one?")
        cfg = eng.team()
        cfg["limits"]["open_again_minutes"] = 10_000                           # no ordinary reminder here
        eng.write(cfg)
        self.read_keys()                                        # read once, so it is no news any more
        self.alerted()
        self.go(.25, "busy")
        self.assertIn(f"report {self.last_report()}", self.read_keys())
        self.go(1)
        self.assertEqual([self.go(25) for _ in range(4)], [[]] * 4)

    def test_an_ordinary_reminder_allows_the_next_alert(self):
        def remind_every(minutes):
            cfg = eng.team()
            cfg["limits"]["open_again_minutes"] = minutes
            eng.write(cfg)
        remind_every(10_000)
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.done("ada", task, "QUESTION", "which one?")
        self.read_keys()
        self.alerted()
        self.turn(1)
        remind_every(30)
        self.assertEqual(self.go(40), ["notice"])
        remind_every(10_000)
        self.go(.25, "busy")
        self.read_keys()
        self.go(5)
        self.alert_after(50)

    def last_report(self):
        with eng.data() as db:
            return db.execute("SELECT max(id) FROM report").fetchone()[0]

    def read_keys(self):
        with patch("time.time", return_value=self.now):
            found = lead_wake.LeadWake.read_notices("lead")
            lead_wake.LeadWake.mark_read(found)
        return [n["key"] for n in found]

    def test_compaction_renews_the_age_without_a_new_alert(self):
        for first in (False, True):                             # before any alert, and because of one
            with self.subTest(after_alert=first):
                if first:
                    self.alerted()
                    self.go(.25, "busy")
                    self.read()
                with patch("time.time", return_value=self.now):
                    lead_wake.request_compact("lead")
                self.assertEqual(self.go(1), ["compact"])
                self.turn(2, context_left=90)
                if first:
                    self.assertEqual([self.go(25) for _ in range(4)], [[]] * 4)
                else:
                    self.alert_after(50)
                    self.turn(1)
                    self.turn(1)

    def test_activity_retracts_an_unread_alert(self):
        self.alerted()
        self.go(.25, "busy", context_left=59)
        self.assertEqual(len(self.unread()), 1)                 # its own turn may still read it
        self.go(1)
        self.assertEqual(self.unread(), [])
        self.turn(1)
        self.alerted()
        self.go(1)                                              # no turn followed the alert
        self.assertEqual(len(self.unread()), 1)
        self.go(1, context_left=50)
        self.assertEqual((self.unread(), self.read()), ([], []))

    def test_another_session_retracts_an_unread_alert(self):
        self.alerted()
        self.assertEqual(self.go(1, pin=[*self.identity[:2], "999", *self.identity[3:]]), [])
        self.assertEqual(self.unread(), [])

    def test_a_turn_that_ends_between_the_look_and_the_claim(self):
        self.go(49, "busy")
        looks = []

        def observe(*args):
            looks.append(1)
            return dict(self.seen, state="busy" if len(looks) == 1 else "idle")
        with patch.object(lead_wake, "_observe", observe):
            self.assertEqual(self.go(5, "busy"), [])
        self.assertGreater(len(looks), 1)
        self.assertEqual(self.go(), [])
        self.alert_after(50)

    def test_each_lead_has_its_own_age(self):
        cfg = eng.team()
        cfg["meta"].update(lead=["lead", "deputy"], lead_panes={"lead": "%81", "deputy": "%82"},
                           lead_agents={"lead": "codex", "deputy": "agy"})
        cfg["limits"]["cache_minutes"]["deputy"] = 60
        eng.write(cfg)
        busy = set()

        def observe(cfg, who, pane, seat, server):
            return dict(self.seen, pane=pane, pin=[self.pin, pane, *self.identity[2:]], state="busy" if who in busy else "idle")
        with patch.object(lead_wake, "_observe", observe):
            self.go()
            self.go(30)
            busy.add("lead")
            self.go(1)
            busy.clear()
            self.go(1)
            self.assertEqual(self.go(18), ["alert"])            # the deputy, idle for 50 minutes
            with eng.data() as db:
                self.assertEqual({w: e["alerted"] for w, e in read(db, "lead_cache_episodes").items()}, {"lead": False, "deputy": True})
            self.assertEqual(self.go(1), [])


class DefaultAge(CacheAge):
    """The usual lifetime of 30 minutes keeps its margin of 10 minutes."""
    minutes = 30

    def test_margin(self):
        self.alert_after(20)


# The base classes bring fixtures only. Their own tests run in their own files.
for case, base in ((CacheAge, cache.CacheIntegration), (DefaultAge, CacheAge)):
    for name in dir(base):
        if name.startswith("test_"):
            setattr(case, name, None)
del case, base

if __name__ == "__main__":
    unittest.main()
