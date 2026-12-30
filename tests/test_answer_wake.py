"""Each answer has one fixed wake, including answers that keep a task running."""
import json
from unittest.mock import patch, call

from test_ctx import FakeLive
from test_eng import eng
import loop


class AnswerWake(FakeLive):
    def setUp(self):
        super().setUp()
        for target, replacement in (("loop.tops", lambda seat: {}),
                                    ("window.carriers", lambda seat: {"%1": {"ada"}})):
            p = patch(target, replacement)
            p.start()
            self.addCleanup(p.stop)
        self.task_id = self.add(only=["ada"], machines=["bench"])
        self.gets("ada", self.task_id)
        self.set("ada", ago=10)

    def external(self, answer=True):
        cfg = eng.team()
        cfg["members"]["ada"].update(state=["probe"], send=["start"])
        if answer:
            cfg["members"]["ada"]["answer_send"] = ["reply"]
        eng.config("lead", json.dumps(cfg))

    def reply(self, keep=True):
        eng.report("ada", self.task_id, "RED", "failed", self.file, keep=keep)
        eng.answer("lead", self.task_id, "continue")
        with eng.data() as db:
            return eng.col(db, "SELECT max(id) FROM report")[0]

    def twice(self, external, keep=True):
        if external:
            self.external()
        line = loop.line("next", "ada")
        with patch("loop.invoke_send", return_value=(True, "sent")) as send:
            for count in (1, 2):
                rid = self.reply(keep)
                self.round()
                self.round()
                if external:
                    self.assertEqual(send.call_args_list, [call(["reply"], line, retry_busy=False)] * count)
                    self.assertEqual(self.typed_to(), [])
                else:
                    send.assert_not_called()
                    self.assertEqual(self.typed_to(), [line] * count)
                with eng.data() as db:
                    keys = eng.col(db, "SELECT key FROM notice WHERE types='next' AND typed IS NOT NULL ORDER BY id")
                    self.assertEqual(len(keys), count)
                    self.assertTrue(keys[-1].endswith(f" {rid}"), keys)
                self.assertIn("continue", eng.next_task("ada"))
                self.round()
                self.assertEqual(self.used(), {"bench": self.task_id})
            self.round(130)
            self.assertEqual(send.call_count + len(self.typed_to()), 2)
        if keep:
            with eng.data() as db:
                self.assertEqual(eng.col(db, "SELECT act FROM log WHERE act IN ('started','answer started')"), ["started"])

    def test_kept_direct_same_tick(self):
        self.twice(False)

    def test_kept_external_same_tick(self):
        self.twice(True)

    def test_restarted_external_same_tick(self):
        self.twice(True, keep=False)

    def test_consumed_before_idle(self):
        self.reply()
        self.assertIn("continue", eng.next_task("ada"))
        self.round()
        self.assertEqual(self.typed_to(), [])

    def test_unread_answer_expires_on_new_run_even_at_same_time(self):
        self.reply()
        self.edit(self.task_id, hold="pause")
        self.edit(self.task_id, state="READY")
        with eng.data() as db:
            eng.start(db, eng.team(), eng.get(db, self.task_id), "ada")
        self.round()
        self.assertEqual(self.typed_to(), [])

    def test_no_other_task_or_recipient(self):
        self.reply()
        other = self.add(only=["ben"])
        self.gets("ben", other)
        with eng.data() as db:
            self.assertFalse(loop.answer_started(db, self.task_id, "ben"))
            self.assertFalse(loop.answer_started(db, other, "ada"))
            self.assertTrue(loop.answer_started(db, self.task_id, "ada"))

    def test_held_task_has_no_answer_wake(self):
        self.reply()
        self.edit(self.task_id, hold="pause")
        with eng.data() as db:
            self.assertFalse(loop.answer_started(db, self.task_id, "ada"))

    def test_different_owner_cannot_use_an_old_wake(self):
        self.reply()
        with eng.data() as db:
            eng.put(db, self.task_id, member="ben")
            self.assertFalse(loop.answer_started(db, self.task_id, "ada"))
            self.assertFalse(loop.answer_started(db, self.task_id, "ben"))

    def test_unmatched_report_cannot_reuse_a_pending_reply(self):
        self.reply()
        with eng.data() as db:
            eng.store(db, self.task_id, "ANSWER_KEEP", "lead", "continue", "")
            self.assertFalse(loop.answer_started(db, self.task_id, "ada"))

    def test_previous_reminder_does_not_hide_the_next_answer(self):
        self.round(130)
        self.assertEqual(len(self.typed_to()), 1)
        self.now += 1
        self.reply()
        self.round()
        self.assertEqual(self.typed_to(), [loop.line("next", "ada")] * 2)

    def test_newer_report_supersedes_answer(self):
        self.reply()
        eng.report("ada", self.task_id, "GREEN", "passed", self.file)
        self.round()
        self.assertEqual(self.typed_to(), [])

    def test_delay_after_first_delivery_does_not_hide_another_answer(self):
        for count in (1, 2):
            self.reply()
            self.round(5)
            self.assertEqual(self.typed_to(), [loop.line("next", "ada")] * count)
            self.assertIn("continue", eng.next_task("ada"))

    def answer_diagnostics(self):
        return [n["key"] for n in self.lead_notices() if n["key"].startswith("not typed answer ")]

    def test_unread_direct_question_wake_warns_once_after_reminder_delay(self):
        reply = self.reply(keep=False)
        self.round(130)
        self.assertEqual(self.typed_to(), [loop.line("next", "ada")])
        self.round(1)
        self.assertEqual(self.answer_diagnostics(), [])
        self.round(130)
        self.round(400)
        self.assertEqual(self.answer_diagnostics(), [f"not typed answer ada {self.task_id} {reply}"])
        self.assertEqual(self.typed_to(), [loop.line("next", "ada")])

    def test_consumed_or_replaced_direct_question_wake_does_not_warn(self):
        self.reply(keep=False)
        self.round(130)
        self.read()
        self.round(130)
        self.assertEqual(self.answer_diagnostics(), [])

        self.reply(keep=False)
        self.round(130)
        self.reply(keep=False)
        self.round(130)
        self.assertEqual(self.answer_diagnostics(), [])
        self.assertEqual(self.typed_to(), [loop.line("next", "ada")] * 3)

    def test_busy_then_idle_without_answer_send_alerts_once_per_answer(self):
        self.external(answer=False)
        self.set("ada", "busy", wrote=self.now)
        self.reply()
        self.round()
        self.set("ada")
        with patch("loop.invoke_send") as send:
            for count in (1, 2):
                self.round()
                self.round()
                alerts = [n for n in self.lead_notices() if "no answer_send" in n["text"]]
                self.assertEqual(len(alerts), count)
                send.assert_not_called()
                if count == 1:
                    eng.next_task("ada")
                    self.reply()

    def prepared(self, keep):
        """The job of a round that was stopped just before its delivery."""
        jobs = []
        self.reply(keep)
        with patch("loop.run_send", side_effect=lambda job, now, typed: jobs.append(job)):
            self.round()
        self.assertEqual([job["cmd"] for job in jobs], [["reply"]])
        return jobs[0]

    def deliver(self, job, times):
        with patch("loop.invoke_send", return_value=(True, "sent")) as send:
            loop.run_send(job, self.now)
        self.assertEqual(send.call_count, times)

    def read(self):
        self.assertIn("continue", eng.next_task("ada"))

    def reassign(self):
        with eng.data() as db:
            eng.put(db, self.task_id, member="ben")

    def member_is(self, **changed):
        cfg = eng.team()
        cfg["members"]["ada"].update(changed)
        eng.config("lead", json.dumps(cfg))

    def test_a_prepared_wake_is_sent_once(self):
        self.external()
        for keep in (True, False):
            with self.subTest(keep=keep):
                job = self.prepared(keep)
                self.deliver(job, 1)
                self.deliver(job, 0)
                self.read()

    def test_prepared_wake_rechecks_config_after_placement(self):
        self.external()
        job = self.prepared(keep=False)
        place = loop.placed

        def move(*args, **kwargs):
            placed = place(*args, **kwargs)
            self.member_is(answer_send=["other"])
            return placed

        with patch("loop.placed", side_effect=move) as check:
            self.deliver(job, 0)
        check.assert_called_once()

    def change(self, name, keep):
        if name == "read":
            self.read()
        elif name == "replaced":
            self.reply(keep)
        elif name == "reported":
            eng.report("ada", self.task_id, "GREEN", "passed", self.file)
        elif name == "held":
            self.edit(self.task_id, hold="pause")
        elif name == "out":
            eng.out("lead", "ada", "away")
        elif name == "reassigned":
            with eng.data() as db:
                eng.put(db, self.task_id, member="ben")
        elif name == "dry":
            with eng.data() as db:
                loop.value(db, "mode", "dry")
        else:
            cfg = eng.team()
            cfg["members"]["ada"]["answer_send"] = ["other"]
            eng.config("lead", json.dumps(cfg))

    def dropped_before_sending(self, name, keep):
        self.external()
        job = self.prepared(keep)
        self.change(name, keep)
        self.deliver(job, 0)
        self.assertEqual([n for n in self.lead_notices() if n["key"].startswith("not typed answer")], [])
        if name == "replaced":                          # the new answer has its own wake
            with patch("loop.invoke_send", return_value=(True, "sent")) as send:
                self.round()
            send.assert_called_once()

    def dropped_before_typing(self, name, keep, *, after_wake=False):
        self.reply(keep)
        if after_wake:
            self.round(130)
        real, seen = loop.act, []

        def late(db, cfg, seat, s, key):
            seen.append(key)
            db.execute("COMMIT")                        # another command comes before this one has the lock
            self.change(name, keep)
            db.execute("BEGIN IMMEDIATE")
            return real(db, cfg, seat, s, key)

        with patch("loop.act", late):
            self.round(130)
        self.assertEqual([key.split()[0] for key in seen], ["answer"])
        self.assertEqual(self.typed_to(), [loop.line("next", "ada")] if after_wake else [])
        self.assertEqual([n for n in self.lead_notices() if n["key"].startswith("not typed answer")], [])

    def test_prepared_direct_reminder_stays_quiet_if_answer_is_read(self):
        self.dropped_before_typing("read", False, after_wake=True)

    def reminded(self, external, keep):
        if external:
            self.external()
        self.reply(keep)
        self.read()
        with patch("loop.invoke_send", return_value=(True, "sent")):
            self.round(10)
            with eng.data() as db:
                self.assertEqual(eng.col(db, "SELECT key FROM notice WHERE typed IS NOT NULL"), [])
            self.round(130)
        with eng.data() as db:
            return [key.split()[0] for key in eng.col(db, "SELECT key FROM notice WHERE typed IS NOT NULL")]

    def test_a_direct_member_that_read_a_restarting_answer_is_still_reminded(self):
        self.assertEqual(self.reminded(False, False), ["remind"])

    def test_a_direct_member_that_read_a_kept_answer_is_still_reminded(self):
        self.assertEqual(self.reminded(False, True), ["remind"])

    def test_an_external_member_that_read_a_kept_answer_is_still_reminded(self):
        self.assertEqual(self.reminded(True, True), ["remind"])

    def test_an_external_member_gets_no_reminder_after_a_restarting_answer(self):
        self.assertEqual(self.reminded(True, False), [])


def _case(way, name, keep):
    return lambda self: getattr(self, "dropped_before_" + way)(name, keep)


for _way, _names in (("sending", ("read", "replaced", "reported", "held", "out", "dry", "other_command", "reassigned")),
                     ("typing", ("read", "replaced", "reported", "held", "reassigned"))):
    for _name in _names:
        for _keep in (True, False):
            setattr(AnswerWake, f"test_dropped_before_{_way}_when_{_name}_{'kept' if _keep else 'restarted'}", _case(_way, _name, _keep))
