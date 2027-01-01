"""Round timing and the time window for mostly-waiting members."""
from unittest.mock import patch

from test_loop import Loop
import dash
import eng
import loop


class Cadence(Loop):
    def test_default_round_interval_and_countdown(self):
        self.assertEqual(loop.EVERY, 15)
        sleeps = []
        with patch("loop.time.monotonic", side_effect=[0, 0, 0, 15]), \
             patch("loop.time.sleep", side_effect=sleeps.append), \
             patch("loop.one_round"), patch("loop.run_timed"):
            loop.run(2)
        self.assertEqual(sleeps, [0, 15])
        snapshot = {"loop": {"beat": 100, "mode": "dry"}, "dead": [], "folder": "example"}
        self.assertIn("next in 10s", "".join(t for t, _ in dash.header(snapshot, 105, 100)))
        self.assertIn("15 seconds", eng.__doc__)

    def test_fast_rounds_do_not_shorten_wait_observation(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.set("ada", "shell")
        for _ in range(21):
            self.round(15)
        with eng.data() as db:
            self.assertFalse(any(b["key"].startswith("mostly_waits ada ") for b in loop.value(db, "batch") or []))
        for _ in range(60):
            self.round(15)
        with eng.data() as db:
            self.assertTrue(any(b["key"].startswith("mostly_waits ada ") for b in loop.value(db, "batch") or []))

    def test_idle_engine_does_not_scan_for_timed_work_between_rounds(self):
        clock, rounds = [0], []
        def sleep(delay):
            clock[0] += delay
            if clock[0] > 30:
                raise KeyboardInterrupt
        def tick(*args):
            rounds.append(clock[0])
            return None, None
        # Bound a spin even if the scheduler never sleeps or starts an observation.
        with patch("loop.time.monotonic", side_effect=(clock[0] for _ in range(500))), \
             patch("loop.time.sleep", side_effect=sleep), \
             patch("loop._start_observation", side_effect=tick), \
             patch("loop.run_timed") as timed:
            with self.assertRaises(KeyboardInterrupt):
                loop.run()
        self.assertEqual(rounds, [0, 15, 30])
        timed.assert_not_called()
