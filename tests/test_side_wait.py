"""Side-task wakes for members waiting on logs."""
import json
from pathlib import Path
import time
from unittest.mock import patch

import test_ctx
import test_until
from test_eng import eng
import dash
import loop
from engine import side_wait
from store import loop_notices


class SideWait(test_ctx.FakeLive):
    def setUp(self):
        super().setUp()
        carriers = patch("window.carriers", return_value={"%1": {"ada"}})
        carriers.start()
        self.addCleanup(carriers.stop)

    def watch(self, task):
        log = Path(self.dir, "job.log")
        by = time.strftime("%H:%M", time.localtime(self.now + 25 * 60))
        eng.until("ada", task, str(log), ["DONE"], by)
        return log

    def main_wait(self):
        main = self.add(only=["ada"], machines=["bench"])
        self.gets("ada", main)
        return main, self.watch(main)

    def waits(self):
        with eng.data() as db:
            return loop.value(db, "untils")

    def assert_wakes(self, count):
        self.assertEqual(self.typed_to(), [loop.line(loop.NEXT, "ada")] * count)

    def test_threshold_dashboard_once_and_side_handout_preserves_main_wait(self):
        main, log = self.main_wait()
        side = self.add(side=True, only=["ada"])
        with eng.data() as db:
            loop.value(db, "wait_hist", {"ada": [1] * loop.WAIT_ROUNDS})
        self.set("ada", ago=600)
        before = self.round(179)
        self.assertFalse(any(mark == "ACT" and who == "ada" and task == side for mark, who, task, _ in before))
        self.assert_wakes(0)
        status = dash.snapshot()
        self.assertIn(f"waits for {log.name}", status["plain"]["ada"])
        self.assertNotIn("could take side", status["plain"]["ada"])
        self.round(1)
        self.assert_wakes(1)
        status = dash.snapshot()
        self.assertIn(f"could take side task {side}", status["plain"]["ada"])
        screen = dash.plain(dash.picture(status, 95, 35, self.now))
        self.assertIn(f"could take side task {side}", screen)
        # A new loop round and a new idle episode both consult the saved notice.
        self.set("ada")
        self.round(180)
        self.assert_wakes(1)
        original = self.waits()[str(main)]
        self.assertIn(f"Task {side} ", eng.next_task("ada"))
        self.assertEqual(self.waits()[str(main)], original)
        self.assertEqual(self.task(main)["state"], "RUNNING")
        self.assertEqual(self.task(side)["member"], "ada")
        self.assertEqual(self.used(), {"bench": main})
        self.add(side=True, only=["ada"])
        self.round(180)
        self.assert_wakes(1)
        self.assertNotIn("could take side", dash.snapshot()["plain"]["ada"])
        log.write_text("DONE\n")
        self.round()
        self.assert_wakes(2)
        self.assertIn("WAIT ENDED", eng.next_task("ada"))

    def test_busy_shell_and_changed_idle_session_block_delivery(self):
        self.main_wait()
        self.add(side=True, only=["ada"])
        for state in ("busy", "shell", "waiting"):
            self.set("ada", state, ago=300)
            self.round(180)
            self.assert_wakes(0)
        self.set("ada", ago=179)
        self.round()
        self.assert_wakes(0)
        judge = loop.judge

        def changed(*args):
            notices = judge(*args)
            self.set("ada", ago=180, session="replacement")
            return notices

        with patch("loop.judge", changed):
            self.round(1)
        self.assert_wakes(0)
        self.round()
        self.assert_wakes(1)

    def test_new_wait_has_its_own_wake_for_the_same_side_task(self):
        main, _ = self.main_wait()
        self.add(side=True, only=["ada"])
        self.set("ada")
        self.round(180)
        self.assert_wakes(1)
        self.watch(main)
        self.round(179)
        self.assert_wakes(1)
        self.round(1)
        self.assert_wakes(2)

    def test_pick_and_delivery_keep_exclusions_rank_and_leases(self):
        self.main_wait()
        self.add(side=True, only=["ada"], seniority="staff")
        self.add(side=True, only=["ben"])
        self.add(side=True, never=["ada"])
        self.add(side=True, only=["ada"], machines=["bench"])
        self.add(side=True, only=["ada"], hold="pause")
        self.set("ada", ago=200)
        self.round(180)
        self.assert_wakes(0)
        side = self.add(side=True, only=["ada"])
        judge = loop.judge

        def hold_before_delivery(db, *args):
            notices = judge(db, *args)
            eng.put(db, side, hold="pause", state="WAITS")
            return notices

        with patch("loop.judge", hold_before_delivery):
            self.round()
        self.assert_wakes(0)
        self.edit(side, state="READY")
        self.round()
        self.assert_wakes(1)

    def test_second_look_returns_to_the_waiting_reviewer(self):
        work = self.add(only=["ben"])
        self.gets("ben", work)
        self.done("ben", work)
        review = self.add(kind="look", side=True, only=["ada"], look_at=[work])
        self.gets("ada", review)
        self.done("ada", review, "NOGO")
        main, _ = self.main_wait()
        self.gets("ben", work)
        self.done("ben", work)
        self.assertEqual(self.task(review)["member"], "ada")
        self.set("ada")
        self.round(180)
        self.assert_wakes(1)
        self.assertIn(f"Task {review} ", eng.next_task("ada"))
        self.assertEqual(self.task(main)["state"], "RUNNING")
        self.assertIn(str(main), self.waits())

    def configure_sender(self, agent=None, answer=True, pane_arg=False):
        cfg = eng.team()
        member = cfg["members"]["ada"]
        member.update(send=["start-new"], state=["read-state"])
        if agent:
            member["agent"] = agent
        if answer:
            member["answer_send"] = ["continue-current", "{pane}"] if pane_arg else ["continue-current"]
        eng.config("lead", json.dumps(cfg))
        return {**cfg, "env": ["ada"], "numbered": []}

    def test_external_send_uses_only_answer_send_and_retries_guarded_busy(self):
        self.configure_sender(pane_arg=True)
        self.main_wait()
        self.add(side=True, only=["ada"])
        self.set("ada", ago=180)
        outcomes = [(None, "busy"), (True, "sent")]
        with patch("loop.invoke_send", side_effect=outcomes) as invoke:
            self.round(180)
            self.round(15)
            self.round(15)
        self.assertEqual(invoke.call_count, 2)
        for attempt in invoke.call_args_list:
            self.assertEqual(attempt.args, (["continue-current", "%1"], loop.line(loop.NEXT, "ada")))
            self.assertTrue(attempt.kwargs["retry_busy"])

    def test_send_only_member_can_pick_side_work_manually(self):
        self.configure_sender(answer=False)
        self.main_wait()
        side = self.add(side=True, only=["ada"])
        self.set("ada")
        with patch("loop.invoke_send") as invoke:
            self.round(180)
        invoke.assert_not_called()
        self.assertIn(f"could take side task {side}", eng.status()["plain"]["ada"])
        self.assertIn(f"Task {side} ", eng.next_task("ada"))

    def prepare(self, cfg, side):
        self.set("ada", ago=180)
        state = self.states[cfg["members"]["ada"]["pane"]]
        with eng.data() as db:
            loop.value(db, "states", {"ada": state})
            task, key = side_wait.offer(db, cfg, "ada", state, self.now, eng.pick)
            self.assertEqual(task["id"], side)
            loop.keep(db, [loop.notice("ACT", key, "ada", side, "side work fits", "", loop.NEXT)], self.now)
            job, notices = loop.prepare_send(db, cfg, state, key)
        self.assertEqual(notices, [])
        self.assertIsNotNone(job)
        return job

    def test_codex_and_agy_recheck_their_guards_before_answer_send(self):
        main, _ = self.main_wait()
        side = self.add(side=True, only=["ada"])
        for agent in ("codex", "agy"):
            with self.subTest(agent=agent):
                cfg = self.configure_sender(agent)
                self.watch(main)
                self.now += 180
                job = self.prepare(cfg, side)
                with patch("loop.placed", return_value=cfg), patch("loop.codex_state") as codex, \
                        patch("loop.agy_ready") as agy, patch("loop.invoke_send", return_value=(True, "sent")) as invoke:
                    codex.return_value = {"state": "waiting"}
                    agy.return_value = False
                    loop.run_send(job, self.now)
                    invoke.assert_not_called()
                    codex.return_value = {"state": "idle"}
                    agy.return_value = True
                    loop.run_send(job, self.now)
                    invoke.assert_called_once_with(["continue-current"], loop.line(loop.NEXT, "ada"), retry_busy=True)

    def test_interrupted_send_cannot_duplicate_the_wake_on_restart(self):
        cfg = self.configure_sender()
        self.main_wait()
        side = self.add(side=True, only=["ada"])
        self.now += 180
        job = self.prepare(cfg, side)
        with patch("loop.invoke_send", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                loop.run_send(job, self.now)
        with eng.data() as db:
            self.assertTrue(side_wait.claimed(db, job["key"]))
            self.assertFalse(loop_notices.was_typed(db, job["key"]))
        with patch("loop.invoke_send") as invoke:
            loop.run_send(job, self.now)
        invoke.assert_not_called()

    def test_external_pick_is_rechecked_after_preparing_the_send(self):
        cfg = self.configure_sender()
        self.main_wait()
        side = self.add(side=True, only=["ada"])
        self.now += 180
        job = self.prepare(cfg, side)
        self.edit(side, never=["ada"])
        with patch("loop.invoke_send", return_value=(True, "sent")) as invoke:
            loop.run_send(job, self.now)
        invoke.assert_not_called()
        with eng.data() as db:
            self.assertFalse(side_wait.claimed(db, job["key"]))


class SideWaitTmux(test_until.UntilTest):
    def _watch_with_side_work(self, *, runs_next):
        main = self.add(only=["ada"])
        self.gets("ada", main)
        eng.until("ada", main, str(Path(self.dir, "job.log")), ["DONE"], self.by_in(25))
        with eng.data() as db:
            wait = loop.value(db, "untils")[str(main)]
        self.assertIsNone(wait["ended"])
        side = self.add(side=True, only=["ada"])
        loop.mode("lead", "live")
        self.round()
        self.round(181)
        line = loop.line("next", "ada")
        self.until(lambda: self.got() == [line], "side-task wake did not reach the private pane")
        # The external stand-in records the line before it executes next. The pane-only one just records it.
        if runs_next:
            self.until(lambda: self.task(side)["state"] == "RUNNING", "stand-in did not claim side work")
        self.round(181)
        self.assertEqual(self.got(), [line])
        typed = [(n["member"], n["task"], n["types"]) for n in self.notices() if n["typed"] is not None]
        self.assertEqual(typed, [("ada", side, loop.NEXT)])
        if not runs_next:
            self.assertIn(f"ALSO YOURS, A SIDE TASK\nTask {side} ", eng.next_task("ada"))
        for number in (main, side):
            task = self.task(number)
            self.assertEqual((task["state"], task["member"], task["side"]), ("RUNNING", "ada", number == side))
        with eng.data() as db:
            self.assertEqual(loop.value(db, "untils")[str(main)], wait)

    def test_claude_side_wake_is_guarded_in_tmux(self):
        self.claude_ada()
        self._watch_with_side_work(runs_next=False)

    def test_answer_send_side_wake_is_guarded_in_tmux(self):
        self.ext_ada()
        self._watch_with_side_work(runs_next=True)
