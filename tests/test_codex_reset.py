"""Managed report clears with missing or late footer evidence, in a private simulated team."""
import os
import subprocess
import sys
from unittest.mock import patch

import test_idle_rotation
from test_eng import ROOT, eng
from agents import codex
from agents.claude_probe import process_started
from test_codex_identity import BLANK, frame, ready
from store import loop_notices
import loop


def thread(at):
    stamp = f"{int(at * 1000):012x}"
    return f"{stamp[:8]}-{stamp[8:]}-7000-8000-000000000001"


class DelayedReset(test_idle_rotation.Rotation):
    locals().update(dict.fromkeys(n for n in dir(test_idle_rotation.Rotation) if n.startswith("test_")))

    def attempt(self, **before):
        self.native_external("codex", context_left=47, **before)
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.round()
        self.now += 1
        os.utime(self.file, (self.now, self.now))
        self.done("ada", task)
        self.screen.clear()
        self.screen.update(state="idle", context_left=47)
        sender = patch("loop.invoke_send", return_value=(False, "unverified"))
        self.send = sender.start()
        self.addCleanup(sender.stop)
        self.round(3600)
        self.send.assert_called_once_with(["answer"], "/clear", retry_busy=False)
        self.send.return_value = (True, "verified")
        self.item = self.stored("idle_rotation")["ada"]
        self.assertEqual(self.item["info"], ["report", self.file])

    def check_paused(self):
        self.assertIn(self.phase(), ("clearing", "blocked"))
        self.assertEqual(self.inbox(), [])
        self.send.assert_called_once()
        with eng.data() as db:
            self.assertFalse(loop_notices.was_typed(db, self.item["key"]))

    def check_verified(self):
        self.assertEqual(self.phase(), "cleared")
        self.assertEqual(self.inbox(), [f"Your context was cleared. Your last report: {self.file}"])
        with eng.data() as db:
            self.assertEqual(loop_notices.typed_at(db, self.item["key"]), self.now)
        self.round(301)
        self.assertEqual(self.phase(), "cleared")
        self.assertEqual(len(self.inbox()), 1)
        self.send.assert_called_once()

    def test_missing_footer_at_claim_preserves_original_identity(self):
        process = [10, [1, 0]]
        self.attempt(session="before", _rotation_process=process)
        self.assertEqual(self.item["phase"], "clearing")
        self.assertEqual(self.item["session"], "before")
        self.assertEqual(self.item["process"], process)
        self.screen.update(session="after", _rotation_process=process, context_left=100)
        self.round(1)
        self.check_paused()
        self.screen.update(user_prompt=False, context_left=23)
        self.round(1)
        self.check_verified()

    def test_first_id_and_empty_meter_wait_for_positive_evidence_after_timeout(self):
        self.attempt()
        self.screen.update(session="after", context_left=100)
        self.round(61)
        self.round(1)
        self.assertEqual(self.phase(), "blocked")
        self.assertEqual(len(self.alerts()), 1)
        self.check_paused()
        self.screen.update(user_prompt=False, session_started_at=self.item["at"] + 1)
        self.round(1)
        self.check_verified()

    def test_report_returns_once_before_the_next_task(self):
        self.attempt(session="before")
        task = self.add(only=["ada"])
        self.screen.update(session="after")
        self.round(65)
        self.check_paused()
        self.screen.update(user_prompt=False)
        self.round(1)
        self.round(1)
        self.assertEqual([call.args[1] for call in self.send.call_args_list], ["/clear", loop.line(loop.NEXT, "ada")])
        result = eng.next_task("ada")
        self.assertIn(f"Your last report: {self.file}", result)
        self.assertIn(f"Task {task} ", result)

    def test_mismatched_or_missing_process_and_old_session_stay_paused(self):
        self.attempt(session="before", _rotation_process=[1, [2, 0]])
        self.screen.update(session="before", user_prompt=False, _rotation_process=[1, [2, 0]])
        self.round(61)
        self.check_paused()
        self.screen.update(session="after", _rotation_process=[2, [2, 0]])
        self.round(1)
        self.check_paused()
        self.screen.pop("_rotation_process")
        self.round(1)
        self.check_paused()

    def test_changed_report_stays_paused_across_later_session_changes(self):
        self.attempt(session="before")
        with open(self.file, "a") as report:
            report.write("changed")
        for session in ("after", "another"):
            self.screen.update(session=session, user_prompt=False)
            self.round(65)
            self.check_paused()

    def test_used_thread_never_confirms_a_clear(self):
        self.attempt()
        self.screen.update(session="after", user_prompt=True, session_started_at=self.now + 1)
        self.round(2)
        self.screen["user_prompt"] = False
        self.round(61)
        self.check_paused()

    def test_legacy_blocked_report_requires_a_verified_blank_start_after_the_claim(self):
        self.attempt()
        legacy = {k: v for k, v in self.item.items() if k not in ("claimed", "agent")}
        legacy.update(phase="blocked", why="the reset command did not verify a context reset")
        self.store(idle_rotation={"ada": legacy})

        after = thread(self.now + 1)
        self.screen.update(codex._identity(frame(ready(after)), "idle"))
        self.round(2)
        self.check_paused()
        self.screen.update(codex._identity(frame(ready(after), history=BLANK), "idle"))
        self.round(1)
        self.check_verified()

    def test_old_or_future_start_and_uncertain_history_stay_paused(self):
        self.attempt()
        self.screen.update(session="first", user_prompt=False)
        self.round(1)
        self.check_paused()
        for started in (self.item["at"] - 1, self.now + 100):
            self.screen.update(session_started_at=started)
            self.round(1)
            self.check_paused()

    def test_draft_dialog_timer_and_changed_pane_do_not_release_prompts(self):
        self.attempt(session="before")
        self.screen.update(session="after", user_prompt=False)
        for hazard in (dict(draft="text"), dict(dialog="choice"), dict(timer_end=self.now + 300)):
            with self.subTest(hazard=hazard), patch.dict(self.screen, hazard):
                self.round(1)
                self.check_paused()
        self.store(idle_rotation={"ada": dict(self.item, pane="%99")})
        self.round(1)
        self.check_paused()

    def test_busy_activity_after_a_claim_cannot_be_discarded(self):
        self.attempt(session="before")
        self.screen.update(state="busy")
        self.round(1)
        self.screen.update(state="idle", session="after", user_prompt=False)
        self.round(61)
        self.check_paused()

    def test_no_recovery_with_a_missing_or_consumed_notice(self):
        self.attempt(session="before")
        self.screen.update(session="after", user_prompt=False)
        self.store(idle_rotation={"ada": dict(self.item, key=self.item["key"] + "missing")})
        self.round(1)
        self.check_paused()
        self.store(idle_rotation={"ada": self.item})
        with eng.data() as db:
            n = loop_notices.by_key(db, self.item["key"])
            loop_notices.mark_typed(db, n["id"], self.now)
        self.round(61)
        self.assertEqual(self.phase(), "blocked")
        self.assertEqual(self.inbox(), [])
        self.send.assert_called_once()

    def test_foreground_identity_must_survive_the_styled_capture(self):
        from agents import codex_layout
        shown = frame(ready())
        plain = "\n".join(shown.rows)
        styled = plain.replace("› ", "› \x1b[2m") + "\x1b[0m"
        with patch("agents.terminal_read.pane_process", return_value=(3, "tty")), \
                patch("agents.codex_input.process_table"), patch("agents.codex_input.foreground", return_value=(10, (10,))), \
                patch("agents.codex_layout.declared", return_value=shown.layout), \
                patch("agents.terminal_read.capture", return_value=styled), \
                patch("agents.codex_layout.process_started", side_effect=[[1, 0], [1, 0], [1, 0], [2, 0]]):
            args = (None, {}, "%1", plain, shown.y, shown.x, shown.width)
            seen = codex._identity(codex_layout.observed_frame(*args), "idle")
            self.assertEqual(seen["_model_identity"], [10, [1, 0]])
            self.assertIsNone(codex_layout.observed_frame(*args))

    def test_new_work_prevents_verifying_an_older_report(self):
        self.attempt(session="before")
        self.now += 1
        self.gets("ada", self.add(only=["ada"]))
        self.screen.update(session="after", user_prompt=False, session_started_at=self.now + 1)
        self.round(61)
        self.check_paused()

    def test_process_change_between_observation_and_claim_cancels_delivery(self):
        self.native_external("codex", context_left=40, session="old", _model_identity=[10, [1, 0]])
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.round()
        self.now += 1
        os.utime(self.file, (self.now, self.now))
        self.done("ada", task)
        with patch("loop.run_send") as prepared:
            self.round(3600)
        self.screen["_model_identity"] = [11, [2, 0]]
        with patch("loop.invoke_send", return_value=(False, "unverified")) as send:
            loop.run_send(*prepared.call_args.args)
            send.assert_not_called()
        self.assertIsNone(self.phase())

    def legacy(self, *, start=4, seen=14, work=-3600, history=None, changes=None):
        """Reopen a pre-upgrade block, including its provisional first sighting of the new thread."""
        self.attempt()
        with eng.data() as db:
            notice = loop_notices.by_key(db, self.item["key"])
            self.assertIsNone(notice["typed"])
            self.at = notice["at"]
        legacy = {k: v for k, v in self.item.items() if k not in ("claimed", "agent")}
        legacy.update(phase="blocked", at=self.at + 12, why="the reset command did not verify a context reset")
        legacy.update(changes or {})
        self.now = self.at + 16
        sid = thread(self.at + start)
        prior = dict(agent="codex", session=sid, start=self.at + seen, seen=self.now, floor=self.at,
                     known=False, prompted=False, work=self.at + work)
        prior.update(history or {})
        state = dict(state="idle", agent="codex", session=sid, since=self.at + seen, used=0)
        self.store(idle_rotation={"ada": legacy}, states={"ada": state},
                   session_work={"members": {"ada": prior}, "worked": []})
        self.screen.update(codex._identity(frame(ready(sid), history=BLANK), "idle"),
                           _model_identity=[os.getpid(), process_started(os.getpid())])

    def still_blocked(self):
        self.round(1)
        self.round(300)
        self.assertEqual(self.phase(), "blocked")
        self.assertEqual(len(self.alerts()), 1)
        self.check_paused()

    def test_pre_upgrade_native_start_during_send_survives_restart(self):
        self.legacy()
        self.assertEqual(self.screen["_codex_start"], self.at + 4)
        self.round(1)
        self.check_verified()
        # A new process reads the durable notice and inbox after another round.
        check = """
import eng
from store import loop_notices, reports
from store.state import value
with eng.data() as db:
    rotation = value(db, "idle_rotation")["ada"]
    assert rotation["phase"] == "cleared"
    assert loop_notices.typed_at(db, rotation["key"]) == rotation["at"]
    assert len(reports.messages(db, "ada")) == 1
"""
        subprocess.run([sys.executable, "-B", "-c", check], cwd=os.path.join(ROOT, "eng"), check=True, timeout=10)

    def test_legacy_waits_for_native_proof_across_rounds(self):
        self.legacy()
        started = self.screen.pop("_codex_start")
        self.screen.update(context_left=100, session_started_at=started, user_prompt=False)
        self.round(1)
        self.check_paused()
        self.screen.update(_codex_start=started)
        self.round(300)
        self.check_verified()

    def test_legacy_requires_a_verified_foreground_process(self):
        self.legacy()
        self.screen.pop("_model_identity")
        self.still_blocked()

    def test_legacy_rejects_a_thread_from_before_the_notice(self):
        self.legacy(start=-1)
        self.still_blocked()

    def test_legacy_rejects_another_thread_in_saved_history(self):
        self.legacy(history={"session": "other"})
        self.still_blocked()

    def test_legacy_rejects_prior_prompt_evidence(self):
        self.legacy(history={"prompted": True})
        self.still_blocked()

    def test_legacy_does_not_skip_work_during_the_send(self):
        self.legacy()
        self.store(busy_after_idle={"ada": self.at + 2})
        self.still_blocked()

    def test_real_claim_wins_over_the_notice(self):
        self.legacy()
        item = self.stored("idle_rotation")["ada"]
        self.store(idle_rotation={"ada": dict(item, claimed=self.at + 5)})
        self.still_blocked()

    def test_legacy_rejects_a_process_born_during_the_send(self):
        self.legacy()
        with patch("engine.codex_reset.process_started_at", return_value=self.at + 1):
            self.still_blocked()

    def test_legacy_cannot_replace_a_known_session_boundary(self):
        self.legacy(history={"known": True})
        self.still_blocked()

    def test_legacy_rejects_recorded_work_between_notice_and_thread_start(self):
        self.legacy(work=2)
        self.still_blocked()

    def test_legacy_rechecks_report_identity(self):
        self.legacy()
        with open(self.file, "a") as f:
            f.write("more")
        self.still_blocked()

    def test_legacy_rejects_a_different_target(self):
        self.legacy(changes={"pane": "%99"})
        self.still_blocked()

    def test_legacy_rejects_an_unrelated_block(self):
        self.legacy(changes={"why": "no fresh handoff before the idle context deadline"})
        self.still_blocked()

    def test_legacy_requires_the_first_sighting_after_the_block(self):
        self.legacy(seen=10)
        self.still_blocked()

    def test_legacy_rejects_a_used_thread(self):
        self.legacy()
        saved = self.stored("session_work")
        saved["worked"].append(self.screen["session"])
        self.store(session_work=saved)
        self.still_blocked()

    def test_legacy_rejects_an_unreadable_birth_token(self):
        self.legacy()
        self.screen["_model_identity"][1] = None
        self.still_blocked()

    def test_legacy_pins_the_first_process_even_if_it_appears_late(self):
        self.legacy()
        identity = self.screen.pop("_model_identity")
        self.round(1)
        self.screen["_model_identity"] = identity
        with patch.dict(self.screen, draft="text"):
            self.round(1)
        self.screen["_model_identity"][0] += 1
        self.still_blocked()

    def dated(self, *, floor=4, seen=16, **old):
        self.legacy()
        saved = self.stored("session_work")
        prior = saved["members"]["ada"]
        prior.update(known=True, start=self.at + 4, floor=self.at + floor, seen=self.at + seen)
        state = dict(self.stored("states")["ada"], _codex_start=self.at + 4,
                     _rotation_process=self.screen["_model_identity"])
        state.update(old)
        self.store(session_work=saved, states={"ada": state})

    def test_dated_legacy_thread_publishes_once(self):
        self.dated()
        self.round(1)
        self.check_verified()

    def test_dated_legacy_requires_prior_native_start(self):
        self.dated(_codex_start=None)
        self.still_blocked()

    def test_dated_legacy_rejects_prior_start_mismatch(self):
        self.dated(_codex_start=self.now)
        self.still_blocked()

    def test_dated_legacy_requires_prior_thread(self):
        self.dated(session=None)
        self.still_blocked()

    def test_dated_legacy_requires_prior_process(self):
        self.dated(_rotation_process=None)
        self.still_blocked()

    def test_dated_legacy_rejects_prior_process_mismatch(self):
        self.dated(_rotation_process=[os.getpid() + 1, process_started(os.getpid())])
        self.still_blocked()

    def test_dated_legacy_rejects_inexact_history(self):
        self.dated(floor=3)
        self.still_blocked()

    def test_dated_legacy_requires_post_block_sighting(self):
        self.dated(seen=10)
        self.still_blocked()

    def test_dated_legacy_waits_for_the_same_native_start(self):
        self.dated()
        start = self.screen["_codex_start"]
        self.screen["_codex_start"] = start + 1
        self.round(1)
        self.check_paused()
        self.screen["_codex_start"] = start
        self.round(1)
        self.check_verified()

    def test_dated_legacy_rejects_a_conflicting_prior_date(self):
        self.dated(session_started_at=self.now)
        self.still_blocked()

    def test_dated_legacy_requires_prior_work_history(self):
        self.dated()
        history = self.stored("session_work")
        del history["members"]["ada"]["work"]
        self.store(session_work=history)
        self.still_blocked()

    def test_dated_legacy_requires_a_blank_prior_screen(self):
        self.dated(draft="text")
        self.still_blocked()
