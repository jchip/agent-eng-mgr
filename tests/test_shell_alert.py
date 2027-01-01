"""The overdue command alert: its limit, process, age and the same text for lead and member."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import subprocess
import time
from unittest import mock

import test_shell_decisions
from test_ctx import FakeLive
from test_eng import eng
from test_session_prompts import answer, queued, user
from agents.claude_socket import named
from domain.values import ActionKind, FixedLine
from engine import task_activity
from lead_wake import LeadWake
import loop


class ShellAlert(FakeLive):
    for name in ("opened", "decision", "wakes", "restart", "fails", "start"):
        locals()[name] = getattr(test_shell_decisions.ShellDecisions, name)

    def limit(self, minutes):
        cfg = eng.team()
        cfg["limits"] = dict(cfg.get("limits", {}), shell_wait_minutes=minutes)
        eng.config("lead", json.dumps(cfg))

    def alert(self, who="ada"):
        with eng.data() as db:
            return task_activity.shell_alert(db, who, self.now)

    def process(self):
        """A disposable command that really runs."""
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child

    def runs(self, pid, started, ago=0, **more):
        self.set("ada", "shell", ago, timer_end=None, shell_pid=pid, shell_started_at=started, **more)

    def shell_notices(self):
        return [n for n in self.lead_notices() if "its own command" in n["text"]]

    def test_the_limit_is_checked_and_replaces_the_default(self):
        cfg = eng.team()
        limits = cfg.get("limits", {})
        for bad in (0, -1, True, 1.5, "10"):
            self.assertTrue(eng.faults(dict(cfg, limits=dict(limits, shell_wait_minutes=bad))), bad)
        self.assertEqual(eng.faults(dict(cfg, limits=dict(limits, shell_wait_minutes=1))), [])
        self.limit(10)
        self.start()
        self.round(599)
        self.assertIsNone(self.alert())
        self.round(1)
        self.assertTrue(self.alert())

    def test_a_shorter_duration_and_an_earlier_due_time_count_first(self):
        self.limit(10)
        short = self.start(minutes=5)
        long = self.start("ben", minutes=60)
        self.round(300)
        self.assertEqual((self.alert()["task"], self.alert("ben")), (short, None))
        self.round(300)
        self.assertEqual(self.alert("ben")["task"], long)
        self.set("ada", "shell", timer_end=None)        # a new command after the due time has passed
        self.round(299)
        self.assertIsNone(self.alert())
        self.round(1)
        self.assertEqual(self.alert()["task"], short)

    def test_lead_and_member_get_the_same_text_with_process_and_age(self):
        task = self.start()
        self.runs(4321, self.now - 300)
        self.round(loop.STUCK)
        alert = self.alert()
        self.assertEqual((alert["task"], alert["key"]), (task, self.decision()["key"]))
        self.assertEqual(alert["text"], self.decision()["text"])
        self.assertIn(alert["text"], self.shell_notices()[0]["text"])
        self.assertIn("waited 25 min for its own command (PID 4321, running 30 min)", alert["text"])

    def test_an_unknown_process_is_named_unknown_and_its_age_estimated(self):
        for pid, started in ((None, None), (0, None), (True, self.now + 9999), ("7", "x"), (-5, -1)):
            with self.subTest(pid=pid, started=started):
                task = self.start()
                self.runs(pid, started)
                self.round(loop.STUCK)
                self.assertIn("(PID unknown, running about 25 min, estimated)", self.alert()["text"])
                self.done("ada", task)

    def test_a_process_found_later_is_added_without_another_wake(self):
        self.start()
        self.round(loop.STUCK)
        key, pane = self.alert()["key"], eng.team()["members"]["ada"]["pane"]
        self.states[pane].update(shell_pid=4321, shell_started_at=self.now - 1560)
        self.round(60)
        self.assertIn("(PID 4321, running 27 min)", self.alert()["text"])
        self.states[pane].update(shell_pid=None, shell_started_at=None)
        self.round(60)
        self.assertIn("(PID 4321, running 28 min)", self.alert()["text"])
        self.assertEqual((self.alert()["key"], len(self.shell_notices())), (key, 1))

    def test_a_turn_beside_the_same_process_keeps_the_alert_and_the_unread_wake(self):
        """AEM's own inbox line makes the member busy. The lead must still hear of the command, once."""
        child, began = self.process(), self.now
        self.start()
        self.runs(child.pid, began)
        self.round(loop.STUCK)
        key = self.alert()["key"]
        for read in (False, True):
            if read:
                LeadWake.mark_read(LeadWake.read_notices("lead"))
            self.set("ada", "busy", wrote=self.now, asked=self.now)
            self.round(15)
            self.assertEqual((self.alert()["key"], self.wakes()), (key, int(not read)))
            self.runs(child.pid, began, asked=self.now)
            self.round(15)
            self.round(loop.STUCK)
            self.assertEqual((self.alert()["key"], self.wakes()), (key, int(not read)))
        self.assertEqual(len(self.shell_notices()), 1)
        self.set("ada", "busy", wrote=self.now)
        child.kill()
        child.wait()
        self.round(15)
        self.assertIsNone(self.alert())
        self.assertEqual(self.opened(), [])

    def asks(self, *records, state="shell", ago=0, **more):
        """The member's transcript as the real reader sees it. Each record is (second, entry)."""
        path = os.path.join(self.dir, "events.jsonl")
        with open(path, "a") as f:
            for at, record in records:
                record["timestamp"] = datetime.fromtimestamp(at, timezone.utc).isoformat()
                f.write(json.dumps(record) + "\n")
        self.set("ada", state, ago, timer_end=None, **{**loop.last_step(path), **more})

    def open_unknown(self):
        """An alert without a PID, after one real prompt. AEM's wake follows two seconds later."""
        self.now = int(self.now)
        self.start()
        self.began = self.now
        self.asks((self.now, user("start it")))
        self.round(loop.STUCK)
        self.now += 2
        self.line = FixedLine(ActionKind.INBOX, "ada", program=eng.__file__, folder=eng.folder())
        return self.alert()["key"]

    def same(self, key, rounds=3):
        for _ in range(rounds):
            self.round(loop.STUCK)
            self.assertEqual(self.alert()["key"], key)
        self.assertEqual(len(self.shell_notices()), 1)

    def test_the_own_inbox_line_is_no_new_prompt_for_an_unknown_process(self):
        key = self.open_unknown()
        peer = f"Incoming message:\n{named(self.line, 'sample')}\n\nEnd of message."
        pin = sha256(b"Incoming message:\n\nEnd of message.").hexdigest()
        for entry in (user(str(self.line)), queued(str(self.line)), user(named(self.line, "sample")), user(peer, origin={"kind": "peer"})):
            with mock.patch("agents.claude_transcript._PEER_WRAPPER", pin):
                self.asks((self.now, entry), ago=self.now - self.began)
            self.round(15)
            self.assertEqual((self.alert()["key"], self.wakes()), (key, 1))
        self.same(key)

    def test_the_turn_of_the_own_wake_keeps_the_alert_of_an_unknown_process(self):
        key = self.open_unknown()
        self.asks((self.now, user(str(self.line))), state="busy")
        self.round(15)
        self.assertEqual((self.alert()["key"], self.wakes()), (key, 1))
        self.asks((self.now, answer()))         # back at the prompt, so the state has a new time
        self.restart()
        self.same(key)
        self.asks(state="idle")
        self.round(15)
        self.assertEqual((self.alert(), self.opened()), (None, []))

    def test_a_real_prompt_around_the_own_wake_still_starts_a_new_wait(self):
        for before in (True, False):
            for state in ("busy", "shell"):
                with self.subTest(before=before, state=state):
                    key = self.open_unknown()
                    real, own = (self.now, user("check the log")), (self.now + (1 if before else -1), user(str(self.line)))
                    self.now += 1
                    self.asks(*((real, own) if before else (own, real)), state=state)
                    self.round(15)
                    self.assertIsNone(self.alert())
                    self.asks()
                    self.round(loop.STUCK)
                    self.assertNotEqual(self.alert()["key"], key)
                    self.set("ada", "idle")
                    self.done("ada", self.alert()["task"])
                    os.remove(os.path.join(self.dir, "events.jsonl"))

    def test_an_own_line_for_another_member_or_session_is_a_prompt(self):
        other = FixedLine(ActionKind.INBOX, "ben", program=eng.__file__, folder=eng.folder())
        self.open_unknown()
        self.asks((self.now, user(str(other))), state="busy")
        self.round(15)
        self.assertIsNone(self.alert())
        self.asks()
        self.round(loop.STUCK)
        self.assertTrue(self.alert())
        self.asks((self.now, user(str(self.line))), state="busy", session="fresh")
        self.round(15)
        self.assertIsNone(self.alert())

    def test_process_evidence_decides_after_the_own_wake(self):
        key = self.open_unknown()
        self.asks((self.now, user(str(self.line))), state="busy")
        self.round(15)
        self.asks(shell_pid=4321, shell_started_at=self.began - 1)
        self.round(15)
        self.assertEqual(self.alert()["key"], key)
        self.assertIn("PID 4321", self.alert()["text"])
        self.asks(shell_pid=4322, shell_started_at=self.now)
        self.round(15)
        self.assertIsNone(self.alert())

    def test_a_process_that_began_after_the_own_wake_is_another_command(self):
        self.open_unknown()
        self.asks((self.now, user(str(self.line))), state="busy")
        self.round(15)
        self.asks(shell_pid=4321, shell_started_at=self.now)
        self.round(15)
        self.assertIsNone(self.alert())

    def test_a_member_without_a_task_keeps_it_through_the_own_wake(self):
        self.now = self.began = int(self.now)
        self.asks((self.now, user("start it")))
        self.round(loop.STUCK)
        key = self.alert()["key"]
        LeadWake.mark_read(LeadWake.read_notices("lead"))
        line = FixedLine(ActionKind.INBOX, "ada", program=eng.__file__, folder=eng.folder())
        self.asks((self.now, user(str(line))), state="busy")
        self.round(15)
        self.asks((self.now, answer()))
        self.same(key)

    def before_the_limit(self, *prompts, task=True, wake=True, after=None, **turn):
        """A lead DM wakes the member a minute before the limit. True when the alert still comes in time."""
        self.now = began = int(self.now)
        self.limit(10)
        if task:
            self.start()
        child = self.process()
        shell = dict(shell_pid=child.pid, shell_started_at=began)
        self.asks((began, user("start it")), **shell)
        self.round(540)
        line = FixedLine(ActionKind.INBOX, "ada", program=eng.__file__, folder=eng.folder())
        self.asks(*((self.now - 1, user(text)) for text in prompts), *([(self.now, user(str(line)))] if wake else []), **dict(dict(state="busy"), **turn))
        self.round(15)
        found = {**shell, **(after(child.pid, began) if after else {})}
        estimated = found.pop("estimated", False)
        self.asks(**found)
        if estimated:
            self.states[eng.team()["members"]["ada"]["pane"]]["since"] = None
        self.round(44)
        self.assertIsNone(self.alert())
        self.round(1)
        return bool(self.alert())

    def test_a_lead_dm_before_the_limit_keeps_the_deadline(self):
        self.assertTrue(self.before_the_limit())
        self.assertIn("waited 10 min", self.alert()["text"])
        self.assertEqual(len(self.shell_notices()), 1)

    def test_a_lead_dm_keeps_the_deadline_without_a_task(self):
        self.assertTrue(self.before_the_limit(task=False))

    def test_a_real_prompt_before_the_dm_starts_a_new_wait(self):
        self.assertFalse(self.before_the_limit("check the log"))

    def test_an_idle_prompt_after_the_dm_starts_a_new_wait(self):
        self.assertFalse(self.before_the_limit(state="idle"))

    def test_another_process_after_the_dm_starts_a_new_wait(self):
        self.assertFalse(self.before_the_limit(after=lambda pid, began: dict(shell_pid=pid + 1)))

    def test_the_same_number_for_a_later_process_after_the_dm_starts_a_new_wait(self):
        self.assertFalse(self.before_the_limit(after=lambda pid, began: dict(shell_started_at=began + 545)))

    def test_an_unknown_process_after_the_dm_starts_a_new_wait(self):
        self.assertFalse(self.before_the_limit(after=lambda pid, began: dict(shell_pid=None, shell_started_at=None)))

    def test_a_turn_without_the_own_line_starts_a_new_wait(self):
        self.assertFalse(self.before_the_limit(wake=False))

    def test_a_new_session_beside_the_same_process_starts_a_new_wait(self):
        self.assertFalse(self.before_the_limit(after=lambda pid, began: dict(session="fresh", asked=None, queued_next=None)))

    def test_an_estimated_time_after_the_dm_starts_a_new_wait(self):
        self.assertFalse(self.before_the_limit(after=lambda pid, began: dict(estimated=True, shell_pid=None, shell_started_at=None)))

    def test_a_real_prompt_after_the_turn_starts_a_new_wait(self):
        self.assertFalse(self.before_the_limit(after=lambda pid, began: dict(asked=self.now, queued_next=None)))

    def test_another_process_or_an_idle_prompt_is_recovery(self):
        child, began = self.process(), self.now
        self.start()
        self.runs(child.pid, began)
        self.round(loop.STUCK)
        old = self.alert()["key"]
        self.runs(child.pid, self.now)      # the same number for a later process
        self.round(15)
        self.assertIsNone(self.alert())
        self.round(loop.STUCK)
        self.assertNotEqual(self.alert()["key"], old)
        self.set("ada", "idle")
        self.round(15)
        self.assertIsNone(self.alert())

    def test_a_member_without_a_task(self):
        began = self.now
        self.runs(4321, began)
        self.round(loop.STUCK - 1)
        self.assertIsNone(self.alert())
        self.round(1)
        alert = self.alert()
        self.assertIsNone(alert["task"])
        self.assertIn("(PID 4321, running 25 min) with no task", alert["text"])
        self.assertEqual((self.decision()["key"], self.decision()["text"], self.decision()["task"]), (alert["key"], alert["text"], None))
        self.assertEqual(self.wakes(), 1)
        LeadWake.mark_read(LeadWake.read_notices("lead"))
        self.fails()
        self.restart()
        self.runs(4321, began, self.now - began)
        self.round(loop.STUCK)
        self.assertEqual(self.alert()["key"], alert["key"])
        self.assertEqual([n["told"] is None for n in self.shell_notices()], [False])
        self.set("ada", "idle")
        self.round(15)
        self.assertEqual((self.alert(), self.opened()), (None, []))

    def test_an_approved_wait_a_timer_and_an_absence_need_no_task_alert(self):
        end = time.strftime("%H:%M", time.localtime(self.now + 2400))
        self.set("ada", "shell", timer_end=None)
        eng.idle_ok("lead", "ada", end, "known wait")
        self.set("ben", "shell", timer_end=self.now + 2400)
        self.set("cleo", "shell", timer_end=None)
        cfg = eng.team()
        cfg["members"]["cleo"]["out"] = "away"
        eng.config("lead", json.dumps(cfg))
        self.round(loop.STUCK)
        self.assertEqual([self.alert(who) for who in ("ada", "ben", "cleo")], [None] * 3)
        self.assertEqual(self.opened(), [])

    def test_an_approval_clears_an_open_alert_at_once(self):
        self.set("ada", "shell", timer_end=None)
        self.round(loop.STUCK)
        self.assertTrue(self.alert())
        eng.idle_ok("lead", "ada", time.strftime("%H:%M", time.localtime(self.now + 2400)), "known wait")
        self.assertIsNone(self.alert())

    def test_a_finished_or_new_task_never_shows_the_old_alert(self):
        task = self.start()
        self.round(loop.STUCK)
        self.done("ada", task)
        self.assertIsNone(self.alert())
        self.round(15)
        self.assertIsNone(self.alert())         # left over from the task, so it counts from here
        self.round(loop.STUCK)
        self.assertIsNone(self.alert()["task"])
        new = self.add(only=["ada"])
        self.gets("ada", new)
        self.assertIsNone(self.alert())
        self.assertEqual(self.opened(), [])
        self.round(15)
        self.assertIsNone(self.alert())

    def test_an_assignment_without_a_pickup_hides_it_at_once(self):
        """Before the next round sees the change."""
        self.set("ada", "shell", timer_end=None)
        self.round(loop.STUCK)
        task = self.add(only=["ada"])
        with eng.data() as db:
            db.execute("UPDATE task SET state = 'RUNNING', member = 'ada' WHERE id = ?", (task,))
        self.assertEqual((self.alert(), self.opened()), (None, []))

    def test_a_task_that_waits_shows_no_alert(self):
        task = self.start()
        self.round(loop.STUCK)
        with eng.data() as db:
            db.execute("UPDATE task SET state = 'WAITS' WHERE id = ?", (task,))
        self.assertFalse([n for n in self.opened() if "its own command" in n["text"]])

    def test_an_unknown_member_has_no_alert(self):
        self.assertIsNone(self.alert("nobody"))
