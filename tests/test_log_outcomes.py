"""Structured task log failures and quiet-log diagnostics on temporary teams."""
import os
from pathlib import Path
import time
from unittest.mock import patch

from test_eng import Case, eng
from engine import log_wait, logs
from store.state import value


class LogOutcomes(Case):
    def setUp(self):
        super().setUp()
        self.path = Path(self.dir, "runner.log")
        self.no_ = self.add(only=["ada"])
        self.gets("ada", self.no_)

    def wait(self):
        with eng.data() as db:
            return value(db, "untils")[str(self.no_)]

    def start(self, *matches, **opts):
        by = time.strftime("%H:%M", time.localtime(time.time() + 1800))
        eng.until("ada", self.no_, str(self.path), list(matches), by, **opts)
        return self.wait()

    def round(self, now):
        seen = log_wait.observe({str(self.no_): self.wait()}, now)
        notices = []
        with eng.data() as db:
            log_wait.apply(db, seen, now)
            log_wait.notices(db, now, lambda *args: notices.append(args), eng.hm)
            for mark, key, who, task, text in notices:
                eng.loop.keep(db, [eng.loop.notice(mark, key, who, task, text, "lead")], now)
        return [text for _, _, _, _, text in notices]

    def test_rejects_invalid_marker_and_stall_settings(self):
        by = time.strftime("%H:%M", time.localtime(time.time() + 1800))
        for opts, error in (({"fail_marker": "bad tag"}, "plain tag"), ({"stall_after": 0}, "1 to 1439")):
            with self.subTest(opts=opts), self.assertRaisesRegex(eng.No, error):
                eng.until("ada", self.no_, str(self.path), ["success"], by, **opts)
        with eng.data() as db:
            self.assertFalse(value(db, "untils"))

    def test_literal_wait_ignores_structured_failure_without_opt_in(self):
        self.path.write_text("working\n")
        work = self.start("all checks passed")
        self.path.write_text("working\nAEM END sample exit=7\n")
        self.assertEqual(self.round(work["at"] + 5), [])
        self.assertIsNone(self.wait()["ended"])
        self.assertGreater(self.wait()["by"], work["at"] + 5)

    def test_structured_failure_at_deadline_wins_after_log_rotation(self):
        self.path.write_text("working\n" * 20)
        work = self.start("all checks passed", fail_marker="sample")
        self.path.rename(self.path.with_suffix(".old"))
        self.path.write_bytes(b"AEM END sample exit=255\r\n")
        with patch.object(logs, "LOG_CHUNK", 7):
            notes = self.round(work["by"])
        self.assertEqual(self.wait()["ended"], "failed")
        self.assertIn("exit code 255", notes[0])
        self.assertIn("Last log change", notes[0])

    def test_marker_requires_a_newline_and_an_earlier_literal_still_wins(self):
        self.path.write_text("working\n")
        work = self.start("success", fail_marker="sample")
        with self.path.open("a") as out:
            out.write("AEM END sample exit=7")
        self.assertEqual(self.round(work["at"] + 5), [])
        self.assertIsNone(self.wait()["ended"])
        with self.path.open("a") as out:
            out.write("\n")
        self.round(work["at"] + 10)
        self.assertEqual(self.wait()["exit_code"], 7)

        work = self.start("success", fail_marker="sample")
        with self.path.open("a") as out:
            out.write("success\nAEM END sample exit=7\n")
        self.assertEqual(self.round(work["at"] + 5), [])
        self.assertEqual(self.wait()["ended"], "matched")

    def test_marker_requires_a_whole_line_across_the_start_boundary(self):
        self.path.write_text("prefix ")
        work = self.start("all checks passed", fail_marker="sample")
        with self.path.open("a") as out:
            out.write("AEM END sample exit=7\n")
        self.assertEqual(self.round(work["at"] + 5), [])
        self.assertIsNone(self.wait()["ended"])
        self.path.write_text("AEM END sample exit=3\n")
        self.round(work["at"] + 10)
        self.assertEqual(self.wait()["exit_code"], 3)

    def test_timeout_uses_a_bounded_tail_and_modification_time(self):
        self.path.write_text("old output\n")
        work = self.start("success", "green")
        with self.path.open("a") as out:
            out.write("still working\n" + "x" * 6000 + " last\x1b[7m\n")
        text, = self.round(work["by"])
        self.assertIn("timed out", text)
        self.assertIn("matches 'success', 'green'", text)
        self.assertIn("Last log change", text)
        self.assertIn("last\\x1b[7m", text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("still working", text)
        self.assertLess(len(text), 450)
        self.assertAlmostEqual(self.wait()["log_info"]["mtime"], os.stat(self.path).st_mtime)
        out = eng.next_task("ada")
        self.assertIn("Last line", out)
        self.assertIn("last\\x1b[7m", out)

    def test_missing_and_unreadable_logs_still_time_out(self):
        for missing in (True, False):
            with self.subTest(missing=missing):
                if not missing:
                    self.path.mkdir()
                work = self.start("success")
                text, = self.round(work["by"])
                self.assertIn("Log missing" if missing else "Log unreadable", text)
                self.assertNotIn("Last line", text)
                self.assertEqual(self.wait()["ended"], "timeout")

    def test_stall_notice_is_once_without_ending_the_wait(self):
        self.path.write_text("working\n")
        work = self.start("success", stall_after=1)
        start = work["at"]
        self.assertEqual(self.round(start + 45), [])
        with self.path.open("a") as out:
            out.write("more progress\n")
        self.assertEqual(self.round(start + 70), [])
        self.assertEqual(self.wait()["changed_at"], start + 70)
        text, = self.round(start + 131)
        self.assertIn("no log change", text)
        self.assertIn("matches 'success'", text)
        self.assertNotIn("Last line", text)
        self.assertIsNone(self.wait()["ended"])
        self.assertEqual(self.round(start + 200), [])
        with self.path.open("a") as out:
            out.write("success\n")
        self.round(start + 205)
        self.assertEqual(self.wait()["ended"], "matched")

    def test_scan_from_a_replaced_wait_cannot_end_the_current_wait(self):
        self.path.write_text("working\n")
        work = self.start("success", fail_marker="sample")
        with self.path.open("a") as out:
            out.write("AEM END sample exit=7\n")
        seen = log_wait.observe({str(self.no_): work}, work["at"] + 1)
        replacement = self.start("success", fail_marker="sample")
        with eng.data() as db:
            log_wait.apply(db, seen, replacement["by"])
        self.assertIsNone(self.wait()["ended"])
        self.round(replacement["by"])
        self.assertEqual(self.wait()["ended"], "timeout")
