"""Session work, independent of context size, through simulated loop rounds."""
import json
import os
from unittest.mock import patch

from test_ctx import FakeLive
from test_eng import eng
from domain.notice import notice
from engine import idle_rotation
from engine.session_activity import fresh
from store import loop_notices
import loop


class Freshness(FakeLive):
    def setUp(self):
        super().setUp()
        self.start = self.now - 1000
        for target, replacement in (("loop.tops", lambda seat: {}),
                                    ("window.carriers", lambda seat: {"%1": {"ada"}}),
                                    ("loop.session_of", lambda cfg, who: self.states["%1"])):
            p = patch(target, replacement)
            p.start()
            self.addCleanup(p.stop)

    def configure(self, **options):
        cfg = eng.team()
        cfg["members"]["ada"].update(options)
        eng.config("lead", json.dumps(cfg))

    def idle(self, used, prompt=False, **more):
        self.set("ada", ago=610, used=used, session_started_at=self.start, user_prompt=prompt, **more)

    def save(self):
        os.utime(self.file, (self.now, self.now))
        loop.save("ada", self.file)

    def test_empty_next_and_save_do_not_trigger_default_or_managed_reset(self):
        self.assertIn("NO TASK FITS", eng.next_task("ada"))
        for managed in (False, True):
            self.configure(manage_context=managed, context=50000)
            for used in (55000, 60000, 120000):
                self.idle(used, asked=self.now - 611, context_left=0)
                self.save()
                self.round(1)
                self.assertEqual(self.typed_to(), [])
                with eng.data() as db:
                    self.assertIsNone(eng.over_limit(db, eng.team(), "ada"))
                    self.assertIsNone(idle_rotation.entry(db, "ada").get("phase"))

    def test_unrelated_work_goes_directly_to_fresh_session(self):
        self.add(only=["ada"])
        self.idle(120000, asked=self.now - 611)
        self.save()
        os.rename(self.file, self.file + ".old")
        self.round()
        self.assertEqual(self.typed_to(), [loop.line("next", "ada")])

    def test_fixed_line_alone_is_not_work_for_an_opaque_member(self):
        self.configure(agent="agy", manage_context=True, send=["start"], answer_send=["answer"])
        with eng.data() as db:
            n = notice("ACT", "next sample", "ada", None, "check", "lead", "next")
            loop_notices.insert(db, self.now, n)
            loop_notices.mark_typed(db, loop_notices.by_key(db, n["key"])["id"], self.now)
            state = dict(state="idle", since=self.now, used=0)
            self.assertEqual(idle_rotation.window(db, eng.team(), "ada", state, {}), (None, None))

    def test_small_session_with_work_keeps_default_assignment_threshold(self):
        self.add(only=["ada"])
        self.idle(20000, True)
        self.round()
        self.assertEqual(self.typed_to(), [loop.line("next", "ada")])
        with eng.data() as db:
            self.assertIs(fresh(db, "ada", self.states["%1"]), False)

    def test_usage_drop_does_not_erase_a_prompt_in_the_same_session(self):
        self.configure(manage_context=True)
        self.set("ada", used=120000, user_prompt=True)
        self.round()
        self.assertEqual(self.typed_to(), [])
        self.set("ada", used=0, user_prompt=False)
        self.round(610)
        self.assertEqual(self.typed_to(), [loop.line("save", "ada")])

    def test_managed_new_id_drops_pending_save_without_clearing(self):
        self.configure(manage_context=True)
        self.idle(20000, True)
        self.round()
        self.save()
        self.set("ada", session="replacement", used=120000, user_prompt=False, session_started_at=self.now + 1)
        self.round(610)
        self.assertEqual(self.typed_to(), [loop.line("save", "ada")])
        with eng.data() as db:
            self.assertIsNone(idle_rotation.entry(db, "ada").get("phase"))

    def test_blocked_recovery_cannot_clear_a_fresh_session(self):
        self.configure(manage_context=True)
        self.idle(120000, asked=self.now - 611)
        with eng.data() as db:
            idle_rotation.remember(db, "ada", dict(phase="blocked", at=self.now - 10, why="interrupted"))
        self.save()
        self.round()
        self.assertEqual(self.typed_to(), [])

    def test_unknown_history_cannot_start_or_retry_managed_reset(self):
        self.configure(manage_context=True)
        for used, left in ((0, 100), (120000, 0)):
            self.set("ada", ago=610, used=used, context_left=left, asked=self.now - 611)
            self.round()
            self.assertEqual(self.typed_to(), [])
        with eng.data() as db:
            idle_rotation.remember(db, "ada", dict(phase="blocked", at=self.now - 1, why="interrupted"))
        self.save()
        self.round()
        self.assertEqual(self.typed_to(), [])

    def test_new_id_and_zero_usage_need_verified_history(self):
        self.configure(manage_context=True)
        self.idle(120000, True, asked=self.now - 611)
        self.save()
        self.round()
        self.assertEqual(self.typed_to(), ["/clear"])
        self.set("ada", session="new", used=0, context_left=100)
        self.round(1)
        with eng.data() as db:
            self.assertEqual(idle_rotation.entry(db, "ada")["phase"], "clearing")
        self.set("ada", session="new", used=0, user_prompt=True)
        self.round(60)
        with eng.data() as db:
            self.assertEqual(idle_rotation.entry(db, "ada")["phase"], "blocked")

    def test_default_clear_does_not_accept_a_different_process(self):
        self.idle(120000, True, model="sample", _model_identity=[10, [1, 0], "boot", "%1", "member"])
        self.save()
        self.states["%1"]["asked"] = self.now - 10
        self.round()
        self.assertEqual(self.typed_to(), ["/clear"])
        self.set("ada", session="new", user_prompt=False, model="sample",
                 _model_identity=[11, [2, 0], "boot", "%1", "member"])
        self.round(1)
        with eng.data() as db:
            self.assertNotIn("confirmed", loop.value(db, "clear_contexts")["ada"])

    def test_recovery_requires_the_original_session_when_known(self):
        self.configure(manage_context=True)
        self.idle(120000, True, asked=self.now - 611)
        self.save()
        with eng.data() as db:
            item = idle_rotation.remember(db, "ada", dict(phase="blocked", at=self.now - 1, session="sess-ada"))
            key = idle_rotation.recovery_key(db, "ada", item)
            for sid in ("sess-ada", None, "new"):
                seen = dict(self.states["%1"], session=sid)
                allowed = idle_rotation.permits(db, eng.team(), "ada", seen, self.now, loop.CLEAR, key)
                self.assertEqual(allowed, sid == "sess-ada")

    def test_default_idle_and_out_still_honor_cost_thresholds(self):
        self.idle(20000, True)
        self.round()
        self.assertEqual(self.typed_to(), [])
        self.idle(60000, True)
        self.round()
        self.assertEqual(self.typed_to(), [loop.line("save", "ada")])
        eng.out("lead", "ben", "away")
        self.set("ben", used=60000, user_prompt=True, session_started_at=self.start)
        self.round()
        self.assertEqual(self.typed_to("ben"), [loop.line("save", "ben")])

    def test_fresh_out_with_handoff_does_not_restart(self):
        self.configure(state=["probe"], send=["start"], answer_send=["answer"], restart=["restart"])
        eng.out("lead", "ada", "away")
        self.idle(120000, asked=self.now - 611, timer_end=self.now + 900)
        self.save()
        with patch("loop.invoke_send", return_value=(True, "sent")) as send:
            self.round()
            send.assert_not_called()
        os.rename(self.file, self.file + ".old")
        self.round(1)
        self.assertFalse(any("cannot clear" in n["text"] for n in self.lead_notices()))

    def test_report_at_zero_usage_counts_as_work_without_forcing_a_reset(self):
        self.idle(0)
        self.round()
        first = self.add(only=["ada"])
        self.gets("ada", first)
        second = self.add(only=["ada"])
        self.now += 1
        os.utime(self.file, (self.now, self.now))
        self.assertIn(f"Task {second} ", self.done("ada", first))
        self.assertEqual(self.task(second)["state"], "RUNNING")
        with eng.data() as db:
            self.assertIs(fresh(db, "ada", self.states["%1"]), False)

    def test_managed_task_at_zero_and_new_session_after_clear(self):
        self.configure(manage_context=True)
        self.idle(0, context_left=100, asked=self.now - 611)
        self.round()
        self.gets("ada", self.add(only=["ada"]))
        self.round(301)
        self.assertEqual(self.typed_to(), [loop.line("save", "ada")])
        self.save()
        self.round(1)
        self.assertEqual(self.typed_to()[-1], "/clear")
        self.start = self.now + 1
        self.set("ada", session="new", user_prompt=False, session_started_at=self.start, used=120000)
        self.round(1)
        with eng.data() as db:
            self.assertEqual(idle_rotation.entry(db, "ada")["phase"], "cleared")
        self.set("ada", session="new", used=120000, user_prompt=False, session_started_at=self.start,
                 asked=self.now, wrote=self.now)
        self.round(610)
        self.assertEqual(self.typed_to(), [loop.line("save", "ada"), "/clear", loop.line("next", "ada")])

    def test_managed_send_rechecks_freshness_before_claim(self):
        self.configure(manage_context=True, state=["probe"], send=["start"], answer_send=["answer"])
        self.idle(120000, True)
        with patch("loop.run_send") as prepared:
            self.round()
        job = prepared.call_args.args[0]
        self.idle(120000, session="replacement")
        with patch("loop.invoke_send", return_value=(True, "sent")) as send:
            loop.run_send(job, self.now)
            send.assert_not_called()

    def prepared_reset(self, action):
        restart = {"restart": ["restart"]} if action == loop.RESTART else {}
        self.configure(state=["probe"], send=["start"], answer_send=["answer"], **restart)
        timer = {"timer_end": self.now + 900} if action in (loop.RESTART, loop.END_WAIT) else {}
        self.set("ada", ago=610, used=120000, asked=self.now - 611, session_started_at=self.start, **timer)
        if action != loop.SAVE:
            self.save()
        with patch("loop.run_send") as prepared:
            self.round()
        job = prepared.call_args.args[0]
        self.assertEqual(job["notice"]["types"], action)
        return job

    def check_reset(self, action):
        job = self.prepared_reset(action)
        original = self.states["%1"]
        with patch("loop.invoke_send", return_value=(True, "sent")) as send:
            for change in (dict(user_prompt=False), dict(session="other", user_prompt=True),
                           dict(session=None), dict(session_started_at=self.now), dict(state="busy"),
                           dict(draft=True), dict(dialog=True), dict(since=self.now), dict(asked=self.now)):
                with self.subTest(change=change):
                    self.states["%1"] = dict(original, **change)
                    loop.run_send(job, self.now)
                    send.assert_not_called()
            self.states["%1"] = original
            loop.run_send(job, self.now)
            send.assert_called_once_with(job["cmd"], job["text"], retry_busy=False)

    def test_recheck_external_save(self):
        self.check_reset(loop.SAVE)

    def test_recheck_external_restart(self):
        self.check_reset(loop.RESTART)

    def test_recheck_external_clear(self):
        self.check_reset(loop.CLEAR)

    def test_recheck_external_end_wait(self):
        self.check_reset(loop.END_WAIT)

    def test_recheck_external_pin_mode_and_config_during_probe(self):
        job = self.prepared_reset(loop.SAVE)
        with patch("loop.invoke_send", return_value=(True, "sent")) as send:
            for key, change in (("tmux", [42, 42]), ("mode", "dry")):
                with eng.data() as db:
                    original = loop.value(db, key)
                    loop.value(db, key, change)
                loop.run_send(job, self.now)
                send.assert_not_called()
                with eng.data() as db:
                    loop.value(db, key, original)

            def change_target(member, seat):
                self.configure(answer_send=["changed"])
                return self.states["%1"]

            with patch("loop.look", change_target):
                loop.run_send(job, self.now)
                send.assert_not_called()

    def test_external_save_rechecks_native_process_with_seats(self):
        self.configure(send=["start"], answer_send=["answer"])
        self.idle(120000, True, _model_identity=[10, [1, 0], "boot", "%1", "member"])
        with patch("loop.run_send") as prepared:
            self.round()
        job = prepared.call_args.args[0]
        with patch("loop.invoke_send", return_value=(True, "sent")) as send, patch("loop.look") as probe:
            probe.return_value = dict(self.states["%1"], _model_identity=[10, [2, 0], "boot", "%1", "member"])
            loop.run_send(job, self.now)
            send.assert_not_called()
            self.assertTrue(callable(probe.call_args.args[1]))
            probe.return_value = self.states["%1"]
            loop.run_send(job, self.now)
            send.assert_called_once()

    def test_restart_requires_the_handoff_at_dispatch(self):
        job = self.prepared_reset(loop.RESTART)
        os.rename(self.file, self.file + ".old")
        with patch("loop.invoke_send", return_value=(True, "sent")) as send:
            loop.run_send(job, self.now)
            send.assert_not_called()

    def test_recheck_external_target_and_latest_round(self):
        job = self.prepared_reset(loop.SAVE)
        with patch("loop.invoke_send", return_value=(True, "sent")) as send:
            self.configure(answer_send=["changed"])
            loop.run_send(job, self.now)
            send.assert_not_called()
            self.configure(answer_send=["answer"])
            with eng.data() as db:
                loop.value(db, "states", {"ada": dict(self.states["%1"], session="other")})
            loop.run_send(job, self.now)
            send.assert_not_called()

    def test_default_save_rechecks_freshness_before_typing(self):
        self.idle(120000, True)
        act = loop.act

        def recheck(*args):
            self.idle(120000, session="replacement")
            return act(*args)

        with patch("loop.act", side_effect=recheck) as attempted:
            self.round()
            attempted.assert_called_once()
        self.assertEqual(self.typed_to(), [])
