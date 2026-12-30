import time
from pathlib import Path
from unittest.mock import patch

from test_eng import Case, eng
import dash


class HandoffWarning(Case):
    def setUp(self):
        with patch("window.server", return_value=None):
            super().setUp()
        self.member = next(iter(eng.team()["members"]))
        self.handoff = Path(self.file)
        self.backup = self.handoff.with_suffix(".saved")
        self.task_id = self.add("resume work")
        self.gets(self.member, self.task_id)
        when = time.strftime("%H:%M", time.localtime(time.time() + 600))
        with patch("loop.session_of", return_value={}):
            eng.later(self.member, self.task_id, when, self.file)
        self.due = self.task(self.task_id)["not_before"]

    def schedule_details(self):
        screen = dash.Screen(False)
        screen.lines(140, 36)
        screen.keys(b"\t\t\r")
        return dash.plain(screen.lines(140, 36))

    def test_next_warns_on_missing_file_and_still_resumes_due_task(self):
        self.handoff.rename(self.backup)
        with patch("time.time", return_value=self.due - 1):
            self.refused(self.member, self.task_id, "not before")
        with patch("time.time", return_value=self.due):
            resumed = eng.next_task(self.member)
            self.assertIn(f"YOUR TASK\nTask {self.task_id} ", resumed)
            self.assertIn(f"Missing state file at {self.file}", resumed)
            self.assertNotIn("Continue from state file", resumed)
            self.assertEqual(self.task(self.task_id)["state"], "RUNNING")

            self.backup.rename(self.handoff)
            resumed = eng.next_task(self.member)
            self.assertIn(f"Continue from state file: {self.file}", resumed)
            self.assertNotIn("Missing state file", resumed)

    def test_schedule_details_warn_while_handoff_is_missing(self):
        self.handoff.rename(self.backup)
        details = self.schedule_details()
        self.assertIn("Handoff missing", details)
        self.assertIn(self.handoff.name, details)
        self.assertIn("Resume through eng next", details)

        self.backup.rename(self.handoff)
        details = self.schedule_details()
        self.assertIn("Handoff   ", details)
        self.assertIn(self.handoff.name, details)
        self.assertNotIn("Handoff missing", details)
        self.assertEqual(self.task(self.task_id)["state"], "READY")
