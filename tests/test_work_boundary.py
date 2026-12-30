"""Member commands through the legacy entry points and their engine boundary."""
import json
import os
import time
from unittest.mock import patch

from test_eng import Case, eng
import loop


class WorkBoundary(Case):
    def test_member_work_is_implemented_in_engine(self):
        names = (
            "start", "messages", "clear_messages", "stopped", "pending_stop", "stop_instructions", "is_look",
            "present", "ask", "consume_untils", "give", "command", "describe", "next_task", "checked", "report_file",
            "store", "report", "over_limit", "settle", "still", "drop_until", "later", "stop_msg", "end_wait_msg", "until",
        )
        for name in names:
            with self.subTest(name=name):
                self.assertTrue(getattr(eng, name).__module__.startswith("engine."))

    def test_start_renders_materialized_task_and_uses_the_command_hook(self):
        cfg = eng.team()
        cfg["kinds"]["run"] = {"level": "low", "helper": "lead"}
        eng.config("lead", json.dumps(cfg))
        task = self.add(kind="run", job=self.file, minutes=20, machines=["bench"])
        now = time.time()
        with patch("time.time", return_value=now), patch("eng.start", wraps=eng.start) as start, \
                patch("eng.describe", wraps=eng.describe) as describe, \
                patch("eng.command", side_effect=lambda name, who: f"fixed {name} {who}"):
            out = eng.next_task("ada", task)
        start.assert_called_once()
        shown = describe.call_args.args[1]
        self.assertEqual((shown["member"], shown["state"], shown["due"]), ("ada", "RUNNING", now + 20 * 60))
        self.assertTrue(out.startswith(f"Read {self.file} and report with: fixed report ada {task} DONE"))
        self.assertIn(f"Waiting for a log? fixed until ada {task}", out)
        self.assertEqual(self.used(), {"bench": task})

    def test_next_hook_failure_rolls_back_report_and_machine_release(self):
        task = self.add(machines=["bench"])
        self.gets("ada", task)
        with patch("eng.give", side_effect=RuntimeError("fixture failure")) as give:
            with self.assertRaisesRegex(RuntimeError, "fixture failure"):
                self.done("ada", task, line="finished work")
        give.assert_called_once()
        self.assertEqual(self.task(task)["state"], "RUNNING")
        self.assertEqual(self.used(), {"bench": task})
        self.assertNotIn("finished work", eng.show(task))

    def test_until_uses_the_log_anchor_and_drops_it_on_completion(self):
        task = self.add()
        self.gets("ada", task)
        end = time.time() + 600
        anchor = {"dev": 1, "ino": 2, "hash": "sample"}
        with patch("eng.clock", return_value=end), patch("loop.log_anchor", return_value=(12, anchor)) as find:
            eng.until("ada", task, self.file, ["ready"], "12:00")
        find.assert_called_once_with(os.path.abspath(self.file))
        with eng.data() as db:
            entry = loop.value(db, "untils")[str(task)]
        self.assertEqual((entry["pos"], entry["anchor"], entry["by"]), (12, anchor, end))
        self.done("ada", task)
        with eng.data() as db:
            self.assertNotIn(str(task), loop.value(db, "untils") or {})
