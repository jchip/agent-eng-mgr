"""Native command waits retain the cache clock until a safe idle delivery."""
import json
from unittest.mock import patch

from test_eng import eng
from test_wait_compact_flow import Waits
from store.state import value


class CommandCache(Waits):
    def setUp(self):
        super().setUp()
        cfg = eng.team()
        cfg["members"]["ada"]["manage_context"] = True
        eng.config("lead", json.dumps(cfg))
        self.task_id = self.working()
        self.start = self.now
        self.command()

    def command(self, **fields):
        self.idle(state="shell", used=198000, **fields)
        self.round()

    def warnings(self):
        return [n for n in self.lead_notices() if "command wait" in n["text"]]

    def test_transcript_maintenance_does_not_repeat_an_expired_warning(self):
        self.command(asked=self.start, wrote=self.start, cache_ends=self.start + 400)
        self.round(400)
        self.now += 10000
        self.command(ago=10400, asked=self.start, wrote=self.now, cache_ends=self.start + 400)
        self.assertEqual(len(self.warnings()), 1)
        risk = eng.status()["idle_cache"]["ada"]
        self.assertEqual((risk["idle_seconds"], risk["risk"]), (10400, "expired"))
        self.assertEqual(self.typed_to(), [])

    def test_a_wait_reset_by_the_old_clock_shows_the_shell_age(self):
        end = self.start + 400
        self.command(asked=self.start, cache_ends=end)
        self.round(400)
        self.now += 10000
        reset = self.now
        with eng.data() as db:      # as saved before transcript writes stopped restarting the clock
            records = value(db, "wait_compact")
            records["ada"].update(since=reset, work=reset)
            value(db, "wait_compact", records)

        def shown(**fields):
            self.command(ago=self.now - self.start, **{"cache_ends": end, "wrote": reset, **fields})
            with eng.data() as db:
                saved = value(db, "wait_compact")["ada"]
            self.assertEqual([saved[k] for k in ("command", "since", "work", "deadline")],
                             [self.start, saved["since"], saved["since"], end])
            return saved["since"], eng.status()["idle_cache"]["ada"]["idle_seconds"]

        self.assertEqual(shown(asked=self.start), (reset, 10400))
        alerts = len(self.warnings())
        self.assertEqual(shown(asked=self.start), (reset, 10400))
        self.assertEqual(shown(), (reset, 0))                       # no prompt evidence
        self.assertEqual(shown(asked=self.start + 1), (reset, 0))   # a later prompt
        self.assertEqual((len(self.warnings()), self.typed_to()), (alerts, []))
        with eng.data() as db:      # the expiry was lost with the reset: nothing is guessed
            records = value(db, "wait_compact")
            records["ada"]["observed_end"] = None
            value(db, "wait_compact", records)
        self.assertEqual(shown(asked=self.start, cache_ends=None), (reset, 0))

    def test_transcript_touch_keeps_threshold_and_missing_deadline_until_new_prompt(self):
        self.command(asked=self.start, cache_ends=self.start + 400)
        self.now += 299
        self.command(ago=299, asked=self.start, wrote=self.now)
        self.assertEqual(self.warnings(), [])
        self.round(1)
        risk = eng.status()["idle_cache"]["ada"]
        self.assertEqual((risk["idle_seconds"], risk["risk"], risk["source"]), (300, "expiring", "observed"))
        self.assertEqual(len(self.warnings()), 1)
        self.command(ago=300, asked=self.now - 2, wrote=self.now - 1)
        self.assertEqual(eng.status()["idle_cache"]["ada"]["idle_seconds"], 2)
        self.round(2700)
        self.assertEqual(len(self.warnings()), 2)
        self.assertEqual(self.typed_to(), [])

    def test_same_transcript_can_compact_on_idle_but_a_later_write_blocks_delivery(self):
        self.now += 2700
        self.command(ago=2700, wrote=self.now)
        self.idle(used=198000, wrote=self.now)
        pane = eng.team()["members"]["ada"]["pane"]
        idle = self.states[pane]
        readings = iter([idle, dict(idle, wrote=self.now + 1)])
        with patch("loop.look", lambda m, seat: next(readings) if m["pane"] == pane else None):
            self.round(1)
        self.assertIsNone(next(readings, None))
        self.assertEqual(self.typed_to(), [])
        self.round()
        self.assertEqual(self.typed_to(), ["/compact"])

    def test_transcript_timestamp_cannot_mask_a_new_prompt_on_idle(self):
        self.now += 2700
        self.command(ago=2700, asked=self.start, wrote=self.now)
        self.idle(used=198000, asked=self.now - 1, wrote=self.now)
        self.round()
        self.assertEqual(self.compacts(), 0)

    def test_blocked_then_idle(self):
        self.round(2699)
        self.assertEqual(self.warnings(), [])
        self.round(1)
        self.assertEqual(self.typed_to(), [])
        self.assertEqual(len(self.warnings()), 1)
        warning = self.warnings()[0]
        self.assertEqual((warning["mark"], warning["helper"]), ("NOW", "lead"))
        self.assertIn("expiring", warning["text"])
        self.round(100)
        self.idle(used=198000)
        self.round()
        self.round(30)
        self.assertNotIn("ada", eng.status()["idle_cache"])
        self.assertEqual(self.typed_to(), ["/compact"])
        self.assertEqual(len(self.warnings()), 1)
        self.assertEqual(self.task(self.task_id)["state"], "RUNNING")

    def test_earlier_deadline_survives_missing_cache_and_late_enter(self):
        self.now += 1
        self.command(cache_ends=self.now + 400)
        self.round(299)
        self.idle(used=198000)
        self.round()
        self.assertEqual(self.compacts(), 0)

        def late(cfg, pane, text, before_enter):
            self.now += 100
            self._type_line(cfg, pane, text, before_enter)

        with patch("window.type_line", late):
            self.round(1)
        self.assertEqual(self.now, self.start + 401)
        self.assertEqual(self.typed_to(), [])
        self.assertEqual(len(self.warnings()), 1)
        self.assertIn("planned", self.warnings()[0]["text"])
        self.round()
        self.assertEqual(len(self.warnings()), 1)

    def test_observed_deadline_survives_missing_and_later_readings(self):
        self.now += 1
        end = self.now + 400
        self.command(ago=1, cache_ends=end, wrote=self.now)
        state = self.states[eng.team()["members"]["ada"]["pane"]]
        del state["cache_ends"]
        self.round(300)
        risk = eng.status()["idle_cache"]["ada"]
        self.assertEqual((risk["risk"], risk["source"]), ("expiring", "observed"))
        self.assertIn("(observed)", self.warnings()[0]["text"])
        state["cache_ends"] = end + 600
        self.round(100)
        risk = eng.status()["idle_cache"]["ada"]
        self.assertEqual((risk["risk"], risk["source"]), ("expired", "observed"))
        self.assertEqual(len(self.warnings()), 1)

    def test_distinct_episodes_and_expiry(self):
        for count in (1, 2):
            self.round(2700)
            self.round(900)
            risk = eng.status()["idle_cache"]["ada"]
            self.assertEqual(risk["risk"], "expired")
            self.assertEqual(len(self.warnings()), count)
            self.idle(used=198000)
            self.round()
            self.assertEqual(self.typed_to(), [])
            self.now += 1
            self.command()

    def test_reject_stale_idle_and_blocked_input(self):
        self.round(2700)
        for fields in (dict(ago=2701), dict(draft=True), dict(dialog="confirm"), dict(copy_mode=True),
                       dict(session="replacement")):
            self.idle(used=198000, **fields)
            self.round()
            self.assertEqual(self.typed_to(), [], fields)

    def test_native_registration_and_delivery_recheck(self):
        from agents import claude_probe

        self.now += 1
        pane = eng.team()["members"]["ada"]["pane"]
        record = dict(sessionId="fixture", status="shell", statusUpdatedAt=self.now * 1000)
        with patch.object(claude_probe, "registration", return_value=record), \
             patch.object(claude_probe.glob, "glob", return_value=[self.file]):
            self.states[pane] = claude_probe.claude(None, lambda *_: None,
                lambda _: dict(used=198000, user_prompt=True), pane, None)
        self.round(2700)
        self.assertEqual(self.typed_to(), [])
        self.assertEqual(len(self.warnings()), 1)
        idle = dict(self.states[pane], state="idle", since=self.now)
        readings = iter([idle, dict(idle, state="shell")])

        def look(member, seat):
            if member["pane"] == pane:
                return next(readings)

        with patch("loop.look", look):
            self.round()
        self.assertIsNone(next(readings, None))
        self.assertEqual(self.typed_to(), [])
        self.states[pane] = idle
        self.round(1)
        self.assertEqual(self.typed_to(), ["/compact"])

    def test_busy_and_new_work_end_the_episode(self):
        self.round(2699)
        self.idle(state="busy")
        self.round(1)
        self.idle(state="shell", ago=2700)
        self.round()
        self.idle()
        self.round()
        self.assertEqual(self.warnings(), [])
        self.assertEqual(self.typed_to(), [])
        self.now += 1
        self.command()
        self.round(2700)
        self.idle(wrote=self.now)
        self.round()
        self.assertEqual(self.compacts(), 0)
