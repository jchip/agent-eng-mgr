"""A wait at an open dialog counts from its first round. The dialog itself only gets the lead's notice."""
import unittest

import test_wait_compact_flow as flow
from test_eng import eng
from engine import wait_compact
from store.state import value

MIN, CLAUDE = flow.MIN, flow.CLAUDE
ASK = "Run this command?"


class Base(flow.Waits):
    def dialog(self, who="ada", **more):
        self.idle(who, state="waiting", dialog=ASK, **more)

    def record(self, who="ada"):
        with eng.data() as db:
            return (value(db, wait_compact.STATE) or {}).get(who)

    def at_dialog(self, who="ada", **more):
        task = self.working(who)
        self.dialog(who, **more)
        self.round()
        return task

    def dialog_notices(self):
        return [n for n in self.lead_notices() if f"ada Open dialog — {ASK}" in n["text"]]

    def fresh_team(self, name):
        flow.Excluded.new_case(self, name)


class Dialog(Base):
    def test_the_time_at_the_dialog_counts_and_nothing_goes_into_it(self):
        task = self.at_dialog()
        self.assertEqual(self.record()["since"], self.now)
        self.round(CLAUDE)
        self.round(MIN)
        self.assertEqual(self.typed, [])
        self.assertEqual(len(self.dialog_notices()), 1)
        self.assertFalse([n for n in self.lead_notices() if "ada waiting for" in n["text"]])
        for unsafe in ({"draft": True}, {"dialog": ASK}):
            self.idle(**unsafe)
            self.round(1)
            self.assertEqual(self.typed, [])
        self.idle()
        self.round(1)
        self.assertEqual(self.typed_to(), ["/compact"])
        self.round(MIN)
        self.assertEqual(self.compacts(), 1)
        self.assertEqual(self.task(task)["state"], "RUNNING")

    def test_the_threshold_starts_at_the_dialog(self):
        self.at_dialog()
        self.round(30 * MIN)
        self.idle()
        self.round()
        self.cross(CLAUDE - 30 * MIN)

    def test_the_wait_ends_when_the_session_goes_on(self):
        for how in ("busy", "asked", "wrote", "session"):
            with self.subTest(how):
                self.fresh_team(how)
                self.at_dialog()
                self.round(CLAUDE)
                if how == "busy":
                    self.idle(state="busy")
                    self.round(15)
                self.idle(**{"busy": {}, "session": {"session": "another"}}.get(how, {how: self.now}))
                self.round(15)
                self.round(MIN)
                self.assertEqual(self.typed, [])
                self.assertIsNone((self.record() or {}).get("since"))

    def test_a_new_session_at_the_dialog_starts_a_new_wait(self):
        self.at_dialog()
        self.round(30 * MIN)
        self.dialog(session="another")
        self.round()
        self.assertEqual(self.record()["since"], self.now)

    def test_an_answered_question_is_over_even_at_a_dialog(self):
        task = self.question()
        self.dialog()
        self.round(CLAUDE - MIN)
        self.assertTrue(self.record()["identity"].startswith("report "))
        self.cli("answer", task, "json", "--from", "lead")
        self.round(MIN)
        self.assertFalse((self.record() or {}).get("identity", "").startswith("report "))
        self.idle()
        self.round(MIN)
        self.assertEqual(self.compacts(), 0)

    def test_an_opted_out_wait_stays_opted_out(self):
        self.question("ada", "--no-compact")
        self.dialog()
        self.round(CLAUDE)
        self.idle()
        self.round(1)
        self.assertEqual(self.typed, [])

    def test_no_task_out_or_no_real_wait_records_nothing(self):
        self.dialog("ben")
        self.working()
        self.idle()
        self.working("cleo")
        self.dialog("cleo")
        cfg = eng.team()
        cfg["members"]["cleo"]["out"] = "away"
        eng.config("lead", eng.json.dumps(cfg))
        self.round()
        self.assertEqual([self.record(who) for who in ("ada", "ben", "cleo")], [None] * 3)
        for who in ("ada", "ben"):
            self.idle(who)
        self.round(CLAUDE)
        self.assertEqual((self.compacts("ada"), self.compacts("ben")), (0, 0))


class ManagedDialog(Base):
    """Codex and agy members with their own sender."""
    manage, delivered = flow.Managed.manage, flow.Managed.delivered

    def dialog_then_idle(self, agent, threshold):
        self.manage(agent)
        self.at_dialog("ben", agent=agent)
        self.round(threshold)
        self.assertEqual(self.delivered(), 0)
        self.idle("ben", agent=agent)
        self.round(1)
        self.round(15)
        self.assertEqual((self.delivered(), self.compacts("ben")), (1, 0))

    def test_codex(self):
        self.dialog_then_idle("codex", 22 * MIN + 30)

    def test_agy(self):
        self.dialog_then_idle("agy", 3 * MIN)


if __name__ == "__main__":
    unittest.main()
