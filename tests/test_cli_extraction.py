"""Parser and status view public contracts with synthetic data."""
import contextlib
import io
import unittest
from unittest.mock import patch

from test_eng import Case, eng
from cli import help_text
from cli.parser import parser as build_parser
from views.status import render


class CliExtraction(Case):
    def test_public_parser_renders_the_complete_help_text(self):
        self.assertTrue(help_text.__doc__)
        self.assertEqual(eng.__doc__, help_text.__doc__)
        self.assertIn("\n" + eng.__doc__ + "\n", eng.parser().format_help())

    def test_public_parser_and_extracted_parser_agree(self):
        cases = [["next", "--task", "9", "--from", "m1"],
                 ["answer", "2", "reply", "--to", "m2"],
                 ["add", "work", "--kind", "read", "--after", "1,2", "--only", "m1,m2"],
                 ["run", "--rounds", "2"], ["plugin", "try", "sample"],
                 ["schedule", "add", "--in", "5m", "--name", "sample"],
                 ["status", "--json"]]
        for args in cases:
            with self.subTest(args=args):
                self.assertEqual(vars(eng.parser().parse_args(args)), vars(build_parser(eng.__doc__).parse_args(args)))
        next_args = eng.parser().parse_args(["next", "--task", "9", "--from", "m1"])
        self.assertEqual((next_args.cmd, next_args.task, next_args.who), ("next", 9, "m1"))
        task_args = eng.parser().parse_args(["add", "work", "--kind", "read", "--after", "1,2", "--only", "m1,m2"])
        self.assertEqual((task_args.after, task_args.only), ([1, 2], ["m1", "m2"]))
        answer = eng.parser().parse_args(["answer", "2", "reply", "--to", "m2"])
        self.assertEqual((answer.task, answer.line, answer.to), (2, "reply", "m2"))
        self.assertEqual(eng.words("a,,b"), ["a", "b"])
        self.assertEqual(eng.numbers("2,3"), [2, 3])
        self.assertEqual(eng.whole("42"), 42)
        for bad in ("-1", "10000000", "text"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                eng.whole(bad)
        for args in (["run", "--stop", "--rounds", "1"], ["next", "--task", "-1"], ["add", "work"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                eng.parser().parse_args(args)

    def test_status_view_displays_member_task_and_machine_data(self):
        status = {"project": "example", "loop": {"mode": "dry", "beat": None}, "dead": [],
                  "leads": {"lead": "%1"}, "lead_wake": {"count": 2},
                  "lead_context": {"lead": {"context_left": 50}},
                  "members": {"m1": [1], "m2": []}, "names": {"m1": "member", "m2": "other"},
                  "states": {"m1": {"agent": "agy", "state": "idle", "model": "sample-model", "used": 4200, "quota": 9},
                             "m2": {"agent": "codex", "state": "idle", "used": 0, "context_left": 0}},
                  "plain": {"m1": "working", "m2": "free"}, "out": {}, "idle_ok": {}, "rest": {},
                  "tasks": [{"id": 1, "title": "sample task", "state": "RUNNING", "priority": 1, "why": ""}],
                  "ended": {}, "machines": {"bench": {"task": None, "until": None, "hold": None, "busy": None,
                                                        "observation": {"reachability": "reachable", "in_use": True, "in_use_by": "worker"}}}}
        with patch("loop.away_line", return_value="away info"):
            text = eng.screen(status)
            direct = render(status, eng.hm, "away info")
        self.assertEqual(text, direct)
        for expected in ("50% context left", "sample-model", "quota 9%", "0% left", "sample task", "worker", "away info"):
            self.assertIn(expected, text)
