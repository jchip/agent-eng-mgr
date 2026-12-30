import ast
from pathlib import Path
from unittest.mock import patch

from test_eng import Case, eng
from engine.supervisor import team_lock
import loop


class RoundBoundary(Case):
    def test_round_facade_leaves_delivery_implementations_in_place(self):
        source = Path(loop.__file__).read_text()
        functions = {node.name: node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)}
        self.assertTrue({"prepare_send", "run_send", "act"}.issubset(functions))
        with patch("loop.time.time", return_value=42):
            with eng.data() as db:
                loop.value(db, "mode", "off")
            self.assertEqual(loop.one_round(), 42)
        for name in ("one_round", "run", "run_timed", "engine_child"):
            if name in functions:
                entry = functions[name]
                self.assertLessEqual(entry.end_lineno - entry.lineno + 1, 12, name)

    def test_finite_run_reports_progress_after_a_failed_round(self):
        trace = []
        with patch("loop.one_round", side_effect=[RuntimeError("sample"), None]), \
             patch("loop.run_timed", side_effect=lambda now, runner: trace.append("timed")), \
             patch("loop.log"), patch("builtins.print"), patch("loop.time.sleep"):
            loop.run(2, 0, progress=lambda: trace.append("progress"))
        self.assertEqual(trace, ["progress", "timed", "progress"])

    def test_event_run_resolves_callbacks_and_reports_each_completed_poll(self):
        trace = []
        with patch("engine.loop_runtime.EventQueue") as queue, \
             patch("engine.loop_runtime.TimedEvents") as events, \
             patch("loop.one_round", side_effect=lambda: trace.append("round")), \
             patch("loop.run_timed", side_effect=lambda now, runner: trace.append("timed")), \
             patch("loop.check_loop_lock", side_effect=lambda lock: trace.append("lock")), \
             patch("loop.time.time", return_value=100):
            queue.return_value.wait.side_effect = ["round", "probe", "timed", KeyboardInterrupt]
            events.return_value.probe.side_effect = lambda *args: trace.append("probe")
            with self.assertRaises(KeyboardInterrupt):
                loop.run(progress=lambda: trace.append("progress"))
        self.assertEqual(trace, ["lock", "round", "progress", "lock", "probe", "progress",
                                 "lock", "timed", "progress"])
        self.assertEqual(events.return_value.last_attempt, 100)
        self.assertEqual(events.return_value.retry_after, 0)
        events.return_value.close.assert_called_once_with()

    def test_lock_check_rejects_a_replacement_file(self):
        path = Path(self.team) / "loop.lock"
        with team_lock(self.team) as held:
            path.rename(path.with_suffix(".old"))
            path.touch()
            with self.assertRaisesRegex(eng.No, "a second loop could run"):
                loop.check_loop_lock(held)
