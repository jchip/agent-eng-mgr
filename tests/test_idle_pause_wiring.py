"""The command line and the live round reach engine.idle_pause."""
import contextlib
import io
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_eng import Case, eng
from test_loop import Loop
from engine import idle_pause, team_round
from store.state import value
import loop


class Command(Case):
    def test_the_lead_confirms_one_positive_notice_id(self):
        args = eng.parser().parse_args(["idle-confirm", "7", "--from", "lead"])
        self.assertEqual((args.cmd, args.ident, args.who), ("idle-confirm", 7, "lead"))
        for bad in ("0", "-1", "x", "10000000"):
            with self.subTest(bad=bad), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                eng.parser().parse_args(["idle-confirm", bad])
        with patch.object(idle_pause, "confirm", return_value="counted") as confirm:
            before = time.time()
            self.assertEqual(eng.do("idle-confirm", "lead", {"ident": 7}), "counted")
        db, cfg, who, ident, now = confirm.call_args.args
        self.assertEqual((cfg, who, ident), (eng.team(), "lead", 7))
        self.assertTrue(before <= now <= time.time())

    def test_only_a_lead_confirms(self):
        with patch.object(idle_pause, "confirm") as confirm:
            self.no("only lead can", eng.do, "idle-confirm", "ada", {"ident": 7})
        confirm.assert_not_called()

    def test_the_command_runs_through_main_and_is_in_the_help(self):
        out = io.StringIO()
        with patch.object(idle_pause, "confirm", return_value="counted"), contextlib.redirect_stdout(out):
            eng.main(["idle-confirm", "7", "--from", "lead", "--dir", os.environ["ENG_DIR"]])
        self.assertEqual(out.getvalue(), "counted\n")
        self.assertIn("aem idle-confirm ID --from LEAD", eng.__doc__)


class Mode(Case):
    def test_only_a_change_of_mode_resets_the_count(self):
        with patch.object(idle_pause, "reset") as reset:
            eng.do("mode", "lead", {"mode": "dry"})
            self.assertEqual(reset.call_count, 1)
            eng.do("mode", "lead", {"mode": "dry"})
            self.assertEqual(reset.call_count, 1)
            eng.do("mode", "lead", {"mode": "off"})
            self.assertEqual(reset.call_count, 2)
        with eng.data() as db:
            self.assertEqual(value(db, "mode"), "off")


class Round(unittest.TestCase):
    def plan(self, asked):
        events = []
        rules = team_round.Rules(lambda *a: [], lambda *a, **k: [], lambda db, found, now: ["ordinary"],
                                 lambda *a: (None, None))
        panes = SimpleNamespace(restarted=lambda *a: set(), notices=lambda *a: [], team=dict)
        planner = team_round.Planner(panes, rules, lambda db, kept, now: events.append(("keep", kept, now)), None)
        seen = SimpleNamespace(cfg={"members": {}}, states={"ada": {}}, now=5, seat=None, queues={})

        def observe(*args):
            events.append(("observe", args))
            return asked

        with patch.object(idle_pause, "observe", observe), patch.object(team_round, "value"), \
             patch.object(team_round, "update_handout_key"), \
             patch.object(team_round.model_roles, "agy_notices", return_value=[]), \
             patch.object(team_round.model_roles, "unknown_notices", return_value=[]), \
             patch.object(team_round.Planner, "_warn_free_ok"):
            plan = planner.plan("db", seen, [])
        self.assertEqual(plan.actions, ["ordinary"])
        return events, seen

    def test_asks_after_the_ordinary_notices_and_keeps_the_question_once(self):
        asked = {"mark": "NOW", "helper": "lead"}
        events, seen = self.plan(asked)
        self.assertEqual(events, [("keep", ["ordinary"], 5),
                                  ("observe", ("db", seen.cfg, seen.states, 5)),
                                  ("keep", [asked], 5)])

    def test_keeps_nothing_without_a_question(self):
        events, _ = self.plan(None)
        self.assertEqual([e[0] for e in events], ["keep", "observe"])


class Live(Loop):
    """Real rounds and commands. Only the screens and the clock are given, and the mode is set in the store."""

    def asked(self, got, text):
        return [n for n in got if text in n[3]]

    def test_two_replies_lead_to_one_pause_request_and_aem_stays_live(self):
        a = self.add(); self.gets("ada", a); self.done("ada", a)
        for who in eng.team()["members"]:
            self.set(who, ago=3600)
        with eng.data() as db:
            value(db, "mode", "live")
        self.round()
        def read():
            with contextlib.redirect_stdout(io.StringIO()) as shown:
                eng.do("notices", "lead", {"json": False})
            return shown.getvalue()

        read()                                  # the report of the finished task comes first
        for number in (1, 2):
            got = self.round(310)
            if not self.asked(got, "aem idle-confirm"):
                read()                          # the free members' check-in holds the question until it is read
                got = self.round(20)
            self.assertEqual(len(self.asked(got, f"aem idle-confirm {number} ")), 1, got)
            self.no("not shown yet", eng.do, "idle-confirm", "lead", {"ident": number})
            self.assertIn(f"aem idle-confirm {number} ", read())
            self.assertIn(f"{number} of 2", eng.do("idle-confirm", "lead", {"ident": number}))
        got = self.round(20) + self.round(20) + self.round(600)
        self.assertEqual(len(self.asked(got, "pause until further notice")), 1, got)
        with eng.data() as db:
            self.assertEqual(value(db, "mode"), "live")


if __name__ == "__main__":
    unittest.main()
