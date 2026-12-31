"""Process observations for a synthetic agy foreground job with a disappearing helper."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents import agy_snapshot


SHELL, WRAPPER, AGY, HELPER, OTHER = range(4200, 4205)
TTY = "pts/9"
TERMINAL = f"/dev/{TTY}"
PANE = f"{SHELL} 0 zsh {TERMINAL}"
JOB = {SHELL: (1, SHELL, WRAPPER, TTY), WRAPPER: (SHELL, WRAPPER, WRAPPER, TTY),
       AGY: (WRAPPER, WRAPPER, WRAPPER, TTY), HELPER: (AGY, WRAPPER, WRAPPER, TTY)}
REMAINING = {pid: row for pid, row in JOB.items() if pid != HELPER}


class Foreground(unittest.TestCase):
    def setUp(self):
        self.names = {SHELL: ("zsh", 1), WRAPPER: ("wrapper", SHELL), AGY: ("agy", WRAPPER),
                      HELPER: ("helper", AGY), OTHER: ("other", AGY)}
        self.missing = {HELPER}
        self.error = OSError("process unavailable")
        self.pane = Mock(return_value=PANE)
        self.table = Mock(side_effect=(JOB, REMAINING))
        self.birth = Mock(side_effect=lambda pid: [pid, 1])

        def identity(pid):
            if pid in self.missing:
                raise self.error
            return self.names[pid]

        self.identity = Mock(side_effect=identity)
        for target, attr, value in ((agy_snapshot, "process_started", self.birth),
                                    (agy_snapshot.agy_owner, "process", self.identity),
                                    (agy_snapshot.codex_input, "process_table", self.table)):
            hook = patch.object(target, attr, value)
            hook.start()
            self.addCleanup(hook.stop)

    def observe(self):
        return agy_snapshot._process(self.pane, {}, "%1")

    def refuses(self, reads):
        with self.assertRaises((ValueError, OSError)):
            self.observe()
        self.assertEqual(self.table.call_count, reads)

    def test_a_vanished_descendant_allows_one_reread_of_the_same_job(self):
        for error in (OSError("process unavailable"), FileNotFoundError(), ProcessLookupError()):
            with self.subTest(error=error):
                self.error = error
                self.table.reset_mock()
                self.table.side_effect = (JOB, REMAINING)
                self.assertEqual(self.observe(), ((AGY, [AGY, 1]), (TERMINAL, [SHELL, 1], WRAPPER, (AGY, WRAPPER, SHELL))))
                self.assertEqual(self.table.call_count, 2)

    def test_a_complete_job_needs_no_reread(self):
        self.missing.clear()
        self.assertEqual(self.observe()[0], (AGY, [AGY, 1]))
        self.table.assert_called_once()
        self.pane.assert_called_once()

    def test_a_missing_process_must_be_an_agy_descendant(self):
        for missing, first, reads in (({SHELL}, JOB, 0), ({AGY}, JOB, 1), ({WRAPPER}, JOB, 1),
                                      ({HELPER}, {**JOB, HELPER: (SHELL, WRAPPER, WRAPPER, TTY)}, 1)):
            with self.subTest(missing=missing, first=first):
                self.missing = missing
                self.table.reset_mock()
                self.table.side_effect = (first, REMAINING)
                self.refuses(reads)

    def test_refuses_an_unreadable_foreign_helper_without_rereading(self):
        self.error = OSError("process of another user")
        self.refuses(1)

    def test_an_ambiguous_original_job_needs_no_reread(self):
        self.names[OTHER] = ("agy", AGY)
        self.table.side_effect = ({**JOB, OTHER: (AGY, WRAPPER, WRAPPER, TTY)}, REMAINING)
        self.refuses(1)

    def test_the_reread_rejects_a_live_helper_pid_or_a_changed_job(self):
        for second in (JOB, {**REMAINING, HELPER: (1, HELPER, HELPER, "pts/8")},
                       {**REMAINING, OTHER: (AGY, WRAPPER, WRAPPER, TTY)},
                       {**REMAINING, SHELL: (1, OTHER, WRAPPER, TTY)},
                       {**REMAINING, SHELL: (1, SHELL, AGY, TTY)},
                       {**REMAINING, WRAPPER: (1, WRAPPER, WRAPPER, TTY)},
                       {**REMAINING, AGY: (WRAPPER, WRAPPER, WRAPPER, "pts/8")},
                       {**REMAINING, SHELL: (1, SHELL, WRAPPER, "pts/8")},
                       {pid: row for pid, row in REMAINING.items() if pid != AGY}):
            with self.subTest(second=second):
                self.table.reset_mock()
                self.table.side_effect = (JOB, second)
                self.refuses(2)

    def test_the_reread_needs_the_original_pane_and_both_birth_tokens(self):
        for pane in (f"{OTHER} 0 zsh {TERMINAL}", f"{SHELL} 1 zsh {TERMINAL}", f"{SHELL} 0 zsh /dev/pts/8"):
            with self.subTest(pane=pane):
                self.table.reset_mock()
                self.table.side_effect = (JOB, REMAINING)
                self.pane.side_effect = (PANE, pane)
                self.refuses(2)
        self.pane.side_effect = None
        for replaced in (SHELL, AGY):
            with self.subTest(replaced=replaced):
                self.table.reset_mock()
                self.table.side_effect = (JOB, REMAINING)
                self.birth.side_effect = lambda pid: [pid, 2 if pid == replaced and self.table.call_count == 2 else 1]
                self.refuses(2)

    def test_the_reread_rejects_a_shell_that_changes_its_process_image(self):
        original = self.identity.side_effect

        def identity(pid):
            if pid == SHELL and self.table.call_count == 2:
                return "sh", 1
            return original(pid)

        self.identity.side_effect = identity
        self.refuses(2)

    def test_a_second_lookup_failure_is_final(self):
        other = (AGY, WRAPPER, WRAPPER, TTY)
        self.table.side_effect = ({**JOB, OTHER: other}, {**REMAINING, OTHER: other})
        original = self.identity.side_effect

        def identity(pid):
            if pid == OTHER and self.table.call_count == 2:
                raise self.error
            return original(pid)

        self.identity.side_effect = identity
        self.refuses(2)
