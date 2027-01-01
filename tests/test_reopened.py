"""A deliberate READY transition gives a finished task a new delivery."""
import json
from pathlib import Path
import subprocess
import time
from unittest.mock import patch

from test_eng import ROOT, eng
from agents.session_delivery import UNCERTAIN
from engine import ready_assignment
from store import loop_notices
import loop
import test_loop
import test_window


class Reopened(test_loop.Loop):
    def setUp(self):
        super().setUp()
        self.lines = []
        self.uncertain = False

        def type_line(cfg, pane, line, before_enter):
            before_enter()
            self.lines.append(line)
            return UNCERTAIN if self.uncertain else None

        for name, kwargs in (("window.server", {"return_value": ["123", "1"]}),
                             ("window.type_line", {"side_effect": type_line})):
            mocked = patch(name, **kwargs)
            mocked.start()
            self.addCleanup(mocked.stop)
        for who, member in eng.team()["members"].items():
            if who != "ada" and member.get("pane"):
                self.set(who, "busy")
        self.set("ada", ago=400, session="same")
        loop.mode("lead", "live")

    def finish_and_reopen(self, prior, result):
        self.gets("ada", prior)
        self.done("ada", prior, result)
        intervening = self.add(only=["ada"])
        self.gets("ada", intervening)
        self.done("ada", intervening)
        self.edit(prior, state="READY")
        self.assertEqual(self.task(prior)["state"], "READY")

    def test_red_reopen_wakes_once_in_the_same_idle_episode_despite_uncertainty(self):
        no = self.add(only=["ada"])
        self.round()
        self.assertEqual(self.lines, [loop.line("next", "ada")])
        self.finish_and_reopen(no, "RED")
        self.uncertain = True
        self.round()   # Same observation and clock as the first handout.
        self.assertEqual(self.lines, [loop.line("next", "ada")] * 2)
        self.edit(no, state="READY", title="Still the same run")
        self.round(40)
        self.set("ada", ago=400, session="same")
        self.round(40)
        self.assertEqual(self.lines, [loop.line("next", "ada")] * 2)
        self.assertEqual(self.task(no)["state"], "READY")

    def test_nogo_reopen_wakes_again_after_intervening_work(self):
        no = self.add(kind="look", only=["ada"])
        self.round()
        self.assertEqual(len(self.lines), 1)
        self.finish_and_reopen(no, "NOGO")
        self.set("ada", ago=300, session="same")
        self.round()
        self.assertEqual(len(self.lines), 2)
        self.round(600)
        self.assertEqual(len(self.lines), 2)
        self.finish_and_reopen(no, "NOGO")
        self.round()
        self.assertEqual(len(self.lines), 3)

    def test_planned_wake_from_the_previous_run_is_stale(self):
        no = self.add(only=["ada"])
        key = f"next ada old {no}"
        pending = loop.notice("ACT", key, "ada", no, "work fits", "", "next")
        with eng.data() as db:
            loop.keep(db, [pending], self.now)
        self.finish_and_reopen(no, "RED")
        cfg = loop.placed(eng.team())
        state = self.states[cfg["members"]["ada"]["pane"]]
        with eng.data() as db:
            loop.act(db, cfg, None, state, key)
            self.assertIsNone(loop_notices.typed_at(db, key))
        self.assertEqual(self.lines, [])
        self.round()
        self.assertEqual(len(self.lines), 1)

    def test_send_discards_an_old_job_and_invokes_the_new_wake_once(self):
        cfg = eng.team()
        cfg["members"]["ada"]["send"] = ["send"]
        eng.config("lead", json.dumps(cfg))
        no = self.add(only=["ada"])
        with patch("loop.run_send") as queued:
            self.round()
        queued.assert_called_once()
        job = queued.call_args.args[0]
        self.finish_and_reopen(no, "RED")
        placed = loop.placed(eng.team())
        state = self.states[placed["members"]["ada"]["pane"]]
        with eng.data() as db:
            self.assertEqual(loop.prepare_send(db, placed, state, job["key"]), (None, []))
        with patch("loop.invoke_send", return_value=(True, "received")) as invoke:
            loop.run_send(job, self.now)
            invoke.assert_not_called()
            self.round()
            self.round(600)
            invoke.assert_called_once_with(["send"], loop.line("next", "ada"), retry_busy=False)

    def test_reopen_after_the_review_limit_wakes_once_more(self):
        no = self.add(with_look="", look_rounds=1, only=["ada"], look_by=["ben"])
        self.round()
        self.gets("ada", no)
        self.done("ada", no)
        self.gets("ben", no + 1)
        self.done("ben", no + 1, "NOGO", "fix")
        self.round()
        self.assertEqual((self.task(no)["state"], self.lines), ("WAITS", [loop.line("next", "ada")]))
        self.edit(no, state="READY")
        self.round()
        self.edit(no, state="READY")
        self.round(600)
        self.assertEqual(self.lines, [loop.line("next", "ada")] * 2)

    def test_a_ready_edit_inside_a_review_cycle_does_not_wake_again(self):
        no = self.add(with_look="", only=["ada"], look_by=["ben"])
        self.round()
        self.edit(no, state="READY")
        self.round(600)
        self.assertEqual(self.lines, [loop.line("next", "ada")])


class PrivateTmux(test_window.Windows):
    def test_reopened_task_gets_one_fresh_next_in_the_same_session(self):
        self.settings(lambda cfg: cfg["members"]["ada"].update(
            pane=self.window("ada", "-e", "CLAUDE_TOKENS=0")))
        self.live()
        no = self.add(only=["ada"])
        self.round(200)
        self.assertEqual(self.got(), [self.line("next")])
        self.gets("ada", no)
        self.done("ada", no, "RED")
        other = self.add(only=["ada"])
        self.gets("ada", other)
        self.done("ada", other)
        self.edit(no, state="READY")
        self.round(200)
        self.assertEqual(self.got(), [self.line("next")] * 2)
        self.round(400)
        self.assertEqual(self.got(), [self.line("next")] * 2)

    def start_wait(self):
        self.settings(lambda cfg: cfg["members"]["ada"].update(
            pane=self.window("ada", "-e", "CLAUDE_TOKENS=0")))
        self.live()
        no = self.add(only=["ada"])
        self.round(200)
        self.assertEqual(self.got(), [self.line("next")])
        self.gets("ada", no)
        deadline = time.strftime("%H:%M", time.localtime(time.time() + 900))
        self.assertIn("is READY, not before", eng.report("ada", no, "QUESTION", f"WAIT {deadline}"))
        return no

    def test_lifting_timed_wait_delivers_one_next(self):
        no = self.start_wait()
        self.round(100)
        self.assertGreater(self.task(no)["not_before"], time.time())
        self.assertEqual(self.got(), [self.line("next")])
        edit = [str(Path(ROOT, "aem")), "edit", str(no), "--dir", self.team, "--from", "lead"]
        subprocess.run([*edit, "--not-before", ""], check=True, capture_output=True, text=True)
        self.assertFalse(self.task(no)["not_before"])
        with eng.data() as db:
            self.assertEqual(ready_assignment.delivered(db, "ada", {"task": no}), 0)
        before = time.time()
        self.round()
        self.assertEqual(self.got(), [self.line("next")] * 2)
        with eng.data() as db:
            item = loop.value(db, ready_assignment.KEY)["ada"]
            entered = ready_assignment.delivered(db, "ada", item)
            self.assertTrue(ready_assignment.in_progress(db, "ada", item, time.time(), eng.picker.assignment_grace))
        self.assertLessEqual(before, entered)
        self.assertLessEqual(entered, time.time())
        subprocess.run([*edit, "--not-before", "", "--title", "Same handout"], check=True, capture_output=True, text=True)
        result = subprocess.run(
            [edit[0], "run", "--rounds", "1", "--dir", self.team, "--from", "lead"],
            check=True, capture_output=True, text=True, timeout=20)
        self.assertNotIn("the round failed", result.stdout)
        self.round(400)
        self.assertEqual(self.got(), [self.line("next")] * 2)

    def test_timed_wait_delivers_one_next_at_its_deadline(self):
        no = self.start_wait()
        until = self.task(no)["not_before"]
        self.round(until - time.time() - 5)
        self.assertEqual(self.got(), [self.line("next")])
        self.round(10)
        self.assertEqual(self.got(), [self.line("next")] * 2)
        self.round(400)
        self.assertEqual(self.got(), [self.line("next")] * 2)
