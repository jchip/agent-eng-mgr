"""A bare UUID must have a unique meaning in the declared Codex footer."""
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from test_codex_identity import A, B, MODEL, REGULAR, frame
from test_codex_queue import HELP
from agents import codex_queue, terminal_codex
from cli import codex_input as cli
from domain.values import ActionKind, FixedLine


REVERSED = (*REGULAR[:2], *reversed(REGULAR[2:]))
UNKNOWN = f"{MODEL} · ~/sample · {A}"


class AmbiguousThread(unittest.TestCase):
    def test_omission_cannot_turn_a_uuid_branch_into_a_thread(self):
        for items, footer in (
                (REGULAR, UNKNOWN),
                (REVERSED, UNKNOWN),
                (("model", "git-branch", "thread-id"), f"{MODEL} · {A}"),
                (("model", "thread-id", "git-branch"), f"{MODEL} · {A}"),
                (("model", "context-remaining", "git-branch", "thread-id"), f"{MODEL} · Context 37% left · {A}"),
                (("model", "git-branch", "thread-id", "status"), f"{MODEL} · {A} · Ready")):
            with self.subTest(items=items, footer=footer):
                seen = frame(footer, items).footer()
                self.assertIsNone(seen and seen.thread_id)

    def test_a_visible_separator_or_an_ordinary_branch_resolves_the_slots(self):
        for items, rows, location in (
                (REGULAR, f"~/sample · Context 0% left · {A}", ("~/sample",)),
                (REVERSED, f"~/sample · {A} · Context 37% left", ("~/sample",)),
                (REGULAR, f"~/sample · main · {A}", ("~/sample", "main")),
                (REVERSED, f"~/sample · {A} · main", ("~/sample", "main")),
                (("model", "thread-id", "status", "git-branch"), f"{A} · Ready", ())):
            with self.subTest(items=items, rows=rows):
                seen = frame(f"{MODEL} · {rows}", items).idle()
                self.assertIsNotNone(seen)
                self.assertEqual((seen.thread_id, seen.location), (A, location))

    def test_a_uuid_branch_is_rejected_even_with_a_distinct_thread(self):
        for branch in (A, A.upper()):
            for items, rows in ((REGULAR, f"{branch} · Context 37% left · {B}"),
                                (REVERSED, f"{B} · Context 37% left · {branch}")):
                with self.subTest(items=items, rows=rows):
                    seen = frame(f"{MODEL} · ~/sample · {rows}", items).footer()
                    self.assertIsNone(seen and seen.thread_id)

    def test_ambiguous_frame_never_invokes_native_queue(self):
        legacy = frame(f"{MODEL} · Context 37% left · {A}", ("model", "context-remaining", "git-branch", "thread-id"))
        legacy = legacy._replace(rows=(*legacy.rows, "  ? for shortcuts"))
        ambiguous = (frame(UNKNOWN, REGULAR), frame(UNKNOWN, REVERSED), legacy)
        for current in ambiguous:
            with self.subTest(layout=current.layout), tempfile.TemporaryDirectory() as folder:
                delivery = cli.Delivery(folder, "member", False, None, time.monotonic() + 10)
                delivery.capture = Mock(return_value=current)
                delivery.recheck = Mock()
                delivery.send = Mock(side_effect=cli.Refused("guarded composer fallback", 2))
                delivery.run = Mock(side_effect=(HELP, f"Queued message 1 for thread {A}."))
                target = cli.Target(terminal_codex.TmuxCodex("", delivery.run), (), ("10", "20", "%1"), ((31, "born"),))
                line = FixedLine(ActionKind.NEXT, "member", program=cli._PROGRAM, folder=folder)
                expected = "guarded composer fallback" if current is legacy else "not recognizably idle"
                with patch.object(codex_queue, "_local_binary", return_value=("/sample/codex",)):
                    with self.assertRaisesRegex(cli.Refused, expected):
                        delivery.deliver(line, target)
                delivery.run.assert_not_called()
