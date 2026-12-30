"""A log, timeout or answer wake looks at the pause of its own task, not of another one."""
import json
from pathlib import Path
import time
from unittest.mock import patch

from test_ctx import FakeLive
from test_eng import eng
import loop

PAUSES = ("hold", "question", "red")
WAKES = ("matched", "timeout", "answer")


class ScopedWake(FakeLive):
    def setUp(self):
        super().setUp()
        for target, new in (("loop.tops", lambda seat: {}), ("window.carriers", lambda seat: {"%1": {"ada"}})):
            p = patch(target, new)
            p.start()
            self.addCleanup(p.stop)
        self.sent = []

    def configure(self, **options):
        cfg = eng.team()
        cfg["members"]["ada"].update(options)
        eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            loop.value(db, "tmux", self.fake_server)

    def external(self, **options):
        self.configure(send=["start"], answer_send=["reply"], **options)
        p = patch("loop.invoke_send", side_effect=lambda cmd, text, **_: self.sent.append((cmd, text)) or (True, "sent"))
        p.start()
        self.addCleanup(p.stop)

    def pause(self, task, how):
        if how == "red":
            self.done("ada", task, "RED", "failed")
            return
        self.done("ada", task, "QUESTION", "which one?")
        if how == "hold":
            self.edit(task, hold="later")

    def start(self, wake, how=None, target_side=False):
        """A running task whose wake is due, beside a paused one. Returns the target and the other task."""
        main = self.add(only=["ada"], machines=["bench"])
        self.gets("ada", main)
        side = self.add(side=True, only=["ada"])
        eng.next_task("ada", side)
        target, other = (side, main) if target_side else (main, side)
        if how:
            self.pause(other, how)
        if wake == "answer":
            eng.report("ada", target, "RED", "failed", self.file, keep=True)
            eng.answer("lead", target, "continue")
        else:
            log = Path(self.dir, f"{target}.log")
            by = time.strftime("%H:%M", time.localtime(self.now + 120))
            eng.until("ada", target, str(log), ["READY_NOW"], by)
            if wake == "matched":
                log.write_text("READY_NOW\n")
            else:
                self.now += 180
        self.set("ada", ago=10)
        return target, other

    def keys(self):
        with eng.data() as db:
            return eng.col(db, "SELECT key FROM notice WHERE types = 'next' AND typed IS NOT NULL ORDER BY id")

    def fresh_team(self):
        with eng.data() as db:
            for t in eng.col(db, "SELECT id FROM task WHERE state NOT IN ('DONE','DROPPED')"):
                eng.put(db, t, state="DROPPED", hold="", member=None)
            db.execute("DELETE FROM machine_use")
            for key in ("untils", "hold_stops", "answer_receipts"):
                loop.value(db, key, {})
        self.typed.clear()
        self.sent.clear()

    def each(self, check):
        for wake in WAKES:
            for how in PAUSES:
                # Only a main task gets an answer wake.
                for target_side in (False, True) if wake != "answer" else (False,):
                    with self.subTest(wake=wake, how=how, target_side=target_side):
                        self.fresh_team()
                        check(*self.start(wake, how, target_side))

    def test_direct_wake_ignores_the_pause_of_another_task(self):
        def check(target, other):
            before = self.task(other)
            self.round()
            self.round()
            self.assertEqual(self.typed_to(), [loop.line(loop.NEXT, "ada")])
            self.assertIn(f" {target} ", self.keys()[-1])
            self.assertEqual(self.task(other), before)
        self.each(check)

    def sibling_question(self):
        main = self.add(only=["ada"])
        self.gets("ada", main)
        side = self.add(side=True, only=["ada"])
        eng.next_task("ada", side)
        self.pause(side, "question")
        self.set("ada", ago=10)
        return main, side

    def test_direct_answer_wakes_beside_open_question(self):
        main, side = self.sibling_question()
        self.pause(main, "question")
        before = self.task(side)
        eng.answer("lead", main, "continue")
        self.assertEqual(self.task(main)["state"], "RUNNING")
        self.round(loop.REMIND - 1)
        self.assertEqual(self.typed_to(), [])
        self.round(1)
        self.assertEqual(self.typed_to(), [loop.line(loop.NEXT, "ada")])
        self.assertEqual([key.split()[:3] for key in self.keys()], [["answer", "ada", str(main)]])
        self.round(loop.REMIND)
        self.assertIn("continue", eng.next_task("ada"))
        self.round(loop.TELL)
        self.assertEqual(len(self.typed_to()), 1)
        self.assertEqual(self.task(side), before)

    def test_answer_to_second_main_task_leaves_first_question_open(self):
        first = self.add(only=["ada"])
        self.gets("ada", first)
        self.pause(first, "question")
        second = self.add(only=["ada"])
        self.gets("ada", second)
        self.pause(second, "question")
        eng.answer("lead", second, "continue")
        self.set("ada", ago=10)
        self.round(loop.REMIND)
        self.assertEqual(self.typed_to(), [loop.line(loop.NEXT, "ada")])
        self.assertTrue(self.keys()[0].startswith(f"answer ada {second} "))
        self.assertEqual(self.task(first)["state"], "WAITS")

    def test_sibling_question_still_suppresses_ordinary_reminders(self):
        main, _ = self.sibling_question()
        self.round(loop.REMIND)
        self.pause(main, "question")
        eng.answer("lead", main, "continue")
        self.assertIn("continue", eng.next_task("ada"))
        with patch("loop.act", wraps=loop.act) as act:
            self.round(loop.TELL)
            act.assert_not_called()
        self.assertEqual(self.typed_to(), [])

    def test_answer_wake_rechecks_target_with_sibling_question(self):
        main, _ = self.sibling_question()
        self.pause(main, "question")
        eng.answer("lead", main, "continue")
        with self.between(lambda db: eng.put(db, main, state="WAITS", hold="")):
            self.round(loop.REMIND)
        self.assertEqual(self.typed_to(), [])

    def sends_once(self, target, other):
        self.round()
        self.round()
        self.assertEqual(self.sent, [(["reply"], loop.line(loop.NEXT, "ada"))])

    def test_send_wake_ignores_the_pause_of_another_task_and_never_clears(self):
        self.external()
        self.each(self.sends_once)

    def test_managed_wake_ignores_the_pause_of_another_task(self):
        self.external(manage_context=True)
        self.each(self.sends_once)

    def test_paused_target_gets_no_wake(self):
        for send in (False, True):
            if send:
                self.external()
            for wake in WAKES:
                for how in PAUSES:
                    with self.subTest(send=send, wake=wake, how=how):
                        self.fresh_team()
                        target, _ = self.start(wake)
                        self.pause(target, how)
                        self.round()
                        self.assertEqual((self.typed_to(), self.sent), ([], []))

    def between(self, change):
        """Change the team after the decision and before the delivery."""
        judge = loop.judge

        def then(db, *args):
            found = judge(db, *args)
            self.assertIn(loop.NEXT, [n["types"] for n in found])
            change(db)
            return found
        return patch("loop.judge", then)

    def test_direct_delivery_checks_the_target_again(self):
        for wake in WAKES:
            for how, fields, count in (("other", dict(state="WAITS", hold="later"), 1), ("target", dict(state="WAITS", hold="later"), 0),
                                       ("target", dict(state="RED"), 0)):
                with self.subTest(wake=wake, how=how, fields=fields):
                    self.fresh_team()
                    target, other = self.start(wake)
                    with self.between(lambda db: eng.put(db, target if how == "target" else other, **fields)):
                        self.round()
                    self.assertEqual(len(self.typed_to()), count)

    def prepared(self, wake):
        jobs = []
        tasks = self.start(wake)
        with patch("loop.run_send", side_effect=lambda job, now, typed: jobs.append(job)):
            self.round()
        self.assertEqual([job["cmd"] for job in jobs], [["reply"]])
        return jobs[0], *tasks

    def test_send_delivery_checks_the_target_again(self):
        self.external()
        for managed in (False, True):
            self.configure(manage_context=managed)
            for wake in WAKES:
                for paused, hold, count in (("other", "later", 1), ("other", "", 1), ("target", "later", 0), ("target", "", 0)):
                    with self.subTest(managed=managed, wake=wake, paused=paused, hold=hold):
                        self.fresh_team()
                        job, target, other = self.prepared(wake)
                        with eng.data() as db:
                            eng.put(db, target if paused == "target" else other, state="WAITS", hold=hold)
                        loop.run_send(job, self.now)
                        self.assertEqual(len(self.sent), count)

    def test_unconfirmed_stop_of_another_task_goes_first(self):
        for send in (False, True):
            if send:
                self.external()
            for wake in WAKES:
                with self.subTest(send=send, wake=wake):
                    self.fresh_team()
                    _, other = self.start(wake)
                    self.edit(other, hold="later")
                    self.round()
                    lines = [text for _, text in self.sent] if send else self.typed_to()
                    self.assertEqual(lines, [loop.line(loop.STOP, "ada")])

    def test_unconfirmed_stop_after_the_job_was_prepared_blocks_the_send(self):
        self.external()
        for wake in WAKES:
            with self.subTest(wake=wake):
                self.fresh_team()
                job, _, other = self.prepared(wake)
                self.edit(other, hold="later")
                loop.run_send(job, self.now)
                self.assertEqual(self.sent, [])

    def test_member_state_still_blocks_a_scoped_wake(self):
        for state in ("busy", "waiting"):
            with self.subTest(state=state):
                self.fresh_team()
                self.start("matched", "hold")
                self.set("ada", state, wrote=self.now)
                self.round()
                self.assertEqual(self.typed_to(), [])

    def test_only_a_running_target_lifts_the_guard(self):
        target, other = self.start("matched", "hold")
        with eng.data() as db:
            def why(task):
                return loop.never_type(db, "ada", "idle", what=loop.NEXT, target=task)
            self.assertIsNone(why(target))
            self.assertIn("is stopped", why(None))
            self.assertIn("is stopped", why(other))
            eng.put(db, target, member="ben")
            self.assertIn("is stopped", why(target))
