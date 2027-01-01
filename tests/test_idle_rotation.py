"""Exercise context rotation through the loop with a simulated clock and panes."""
import json
import os
import time
from unittest.mock import patch

from test_ctx import FakeLive
from test_eng import Case, eng
from test_loop import REAL_LOOK
from test_window import Windows
import loop
from domain.values import FixedLine
from engine import codex_reset, idle_rotation
from store.reports import messages


class Configuration(Case):
    def test_rotation_is_boolean_and_external_requires_both_commands(self):
        base = json.dumps(eng.team())
        for transport in ({"agent": "codex"}, {"agent": "agy"}, {"state": ["probe"]}, {"send": ["start"]}):
            with self.subTest(transport=transport):
                cfg = json.loads(base)
                member = cfg["members"]["ada"]
                member.update(transport, manage_context=True)
                self.no("external members need send and answer_send", eng.config, "lead", json.dumps(cfg))
                member.update(send=["start"], answer_send=["answer"])
                eng.config("lead", json.dumps(cfg))
        cfg["members"]["ada"]["manage_context"] = 1
        self.no("must be true or false", eng.config, "lead", json.dumps(cfg))


class Rotation(FakeLive):
    def setUp(self):
        super().setUp()
        self.now = int(self.now)
        for target, replacement in (
            ("loop.tops", lambda seat: {}),
            ("window.carriers", lambda seat: {"%1": {"ada"}}),
            ("loop.session_of", lambda cfg, who: self.states[cfg["members"][who]["pane"]]),
        ):
            p = patch(target, replacement)
            p.start()
            self.addCleanup(p.stop)
        self.configure(manage_context=True)

    def configure(self, **options):
        cfg = eng.team()
        cfg["members"]["ada"].update(options)
        eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            loop.value(db, "tmux", self.fake_server)

    def phase(self):
        with eng.data() as db:
            return idle_rotation.entry(db, "ada").get("phase")

    def set(self, who, state="idle", ago=0, **more):
        super().set(who, state, ago, **more)
        if more.get("session", True) is None:
            self.states[eng.team()["members"][who]["pane"]].pop("session")

    def inbox(self):
        with eng.data() as db:
            return messages(db, "ada")

    def store(self, **values):
        with eng.data() as db:
            for name, new in values.items():
                loop.value(db, name, new)

    def stored(self, name):
        with eng.data() as db:
            return loop.value(db, name)

    def alerts(self):
        return [line for line in self.log().splitlines()
                if " NOW ada " in line and "Automatic prompts are paused" in line]

    def save(self):
        os.utime(self.file, (self.now, self.now))
        loop.save("ada", self.file)

    def native_external(self, agent, **screen):
        self.configure(agent=agent, send=["start"], answer_send=["answer"])
        self.screen = {"state": "idle", **screen}
        other_look = loop.look
        for target, replacement in (
            ("loop.look", lambda m, seat: REAL_LOOK(m, seat) if m.get("agent") == agent else other_look(m, seat)),
            (f"loop.{agent}_state", lambda cfg, pane: dict(self.screen)),
            ("loop.session_of", lambda cfg, who: {}),
        ):
            p = patch(target, replacement)
            p.start()
            self.addCleanup(p.stop)

    def test_agy_without_metrics_checkpoints_running_work_without_reminder_turns(self):
        self.native_external("agy")
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            self.round()
            self.round(480)
            send.assert_not_called()
            task = self.add(only=["ada"], machines=["bench"])
            self.gets("ada", task)
            before = self.task(task)
            self.round(120)
            self.round(29)
            send.assert_not_called()
            self.round(1)
            self.assertEqual(self.phase(), "saving")
            self.now += 1
            self.save()
            self.round()
            self.assertEqual(self.phase(), "cleared")
            self.round(1)
            notices = self.round(600)
            self.assertFalse(any(n[:3] == ("ACT", "ada", task) for n in notices), notices)
            self.assertEqual(self.phase(), "cleared")
        self.assertEqual([call.args for call in send.call_args_list],
                         [(["answer"], loop.line(loop.SAVE, "ada")), (["answer"], "/clear"),
                          (["answer"], loop.line(loop.NEXT, "ada"))])
        self.assertEqual(self.task(task), before)
        self.assertEqual(self.used(), {"bench": task})

    def test_agy_can_remind_new_work_after_a_confirmed_reset(self):
        self.native_external("agy")
        self.configure(state=["probe"])
        probe = {"state": "idle", "since": None, "used": 120}
        with patch("loop.asked", side_effect=lambda _: dict(probe)), patch("loop.invoke_send", return_value=(True, "verified")) as send:
            first = self.add(only=["ada"])
            self.gets("ada", first)
            self.round()
            self.now += 1
            os.utime(self.file, (self.now, self.now))
            self.done("ada", first)
            self.round(299)
            self.assertEqual(self.phase(), "cleared")
            send.assert_called_once_with(["answer"], "/clear", retry_busy=False)

            probe["used"] = 0
            self.now += 1
            new = self.add(only=["ada"])
            self.gets("ada", new)
            self.round(119)
            send.assert_called_once()
            self.round(1)
            self.round(120)
        self.assertEqual([call.args[1] for call in send.call_args_list], ["/clear", loop.line(loop.NEXT, "ada")])

    def test_cold_agy_report_waits_for_reset_before_unrelated_work(self):
        self.native_external("agy")
        task = self.add(only=["ada"])
        self.gets("ada", task)
        unrelated = self.add(only=["ada"])
        self.round()
        self.now += 301
        os.utime(self.file, (self.now, self.now))
        self.assertIn("Context rotation must finish", self.done("ada", task))
        self.assertEqual(self.task(unrelated)["state"], "READY")
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            self.round()
            send.assert_called_once_with(["answer"], "/clear", retry_busy=False)
            self.assertEqual(self.task(unrelated)["state"], "READY")
            self.round(1)
            self.round(120)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args.args, (["answer"], loop.line(loop.NEXT, "ada")))
        self.assertIn(f"Your last report: {self.file}", eng.next_task("ada"))

    def test_opaque_reset_does_not_reuse_work_from_before_reset(self):
        self.native_external("agy")
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.round()
        self.now += 1
        os.utime(self.file, (self.now, self.now))
        self.done("ada", task)
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            self.round(149)
            send.assert_called_once_with(["answer"], "/clear", retry_busy=False)
            self.round(600)
            self.assertEqual(self.phase(), "cleared")
            send.assert_called_once()
            followup = self.add(only=["ada"])
            self.gets("ada", followup)
            self.round(150)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args.args, (["answer"], loop.line(loop.SAVE, "ada")))

    def test_resume_reselects_when_the_prepared_task_changes(self):
        self.native_external("agy")
        first = self.add(only=["ada"])
        self.gets("ada", first)
        self.round()
        self.now += 1
        os.utime(self.file, (self.now, self.now))
        self.done("ada", first)
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            self.round(149)
            removed = self.add(only=["ada"])
            stale = []
            with patch("loop.run_send", side_effect=lambda job, now, typed: stale.append(job)):
                self.round(1)
            self.assertEqual(stale[0]["notice"]["task"], removed)
            self.edit(removed, state="DROPPED")
            replacement = self.add(only=["ada"])
            loop.run_send(stale[0], self.now)
            send.assert_called_once_with(["answer"], "/clear", retry_busy=False)
            self.round(1)
        self.assertEqual([call.args[1] for call in send.call_args_list], ["/clear", loop.line(loop.NEXT, "ada")])
        self.assertIn(f"Task {replacement} ", eng.next_task("ada"))

    def test_expired_opaque_work_allows_a_real_hold_stop(self):
        self.native_external("agy")
        task = self.add(only=["ada"])
        self.gets("ada", task)
        with patch("loop.invoke_send", return_value=(True, "delivered")) as send:
            self.round(301)
            self.assertEqual(self.phase(), "blocked")
            send.assert_not_called()
            self.edit(task, hold="pause")
            self.round(1)
            self.round(1)
        send.assert_called_once_with(["answer"], loop.line(loop.STOP, "ada"), retry_busy=False)
        self.assertEqual(len(self.alerts()), 1)

    def test_expired_opaque_work_allows_a_timed_reservation_stop(self):
        self.native_external("agy")
        work = self.add(priority=3, only=["ada"])
        self.gets("ada", work)
        timed = self.add(priority=1, only=["ada"])
        with eng.data() as db:
            eng.put(db, timed, not_before=self.now + 350)
        with patch("loop.invoke_send", return_value=(True, "delivered")) as send:
            self.round(301)
            self.round(1)
        send.assert_called_once_with(["answer"], loop.line(loop.STOP, "ada"), retry_busy=False)
        self.assertEqual(self.phase(), "blocked")
        self.assertEqual(self.task(work)["state"], "RUNNING")
        self.assertEqual(self.task(timed)["state"], "READY")

    def test_opaque_member_recovers_only_after_registering_new_handoff(self):
        self.native_external("agy")
        task = self.add(only=["ada"])
        self.gets("ada", task)
        with patch("loop.invoke_send", return_value=(False, "verification failed")) as send:
            self.round(150)
            self.now += 1
            self.save()
            self.round()
            self.round(10)
        self.assertEqual([call.args[1] for call in send.call_args_list], [loop.line(loop.SAVE, "ada"), "/clear"])
        self.assertEqual(self.phase(), "blocked")
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            self.round(300)
            send.assert_not_called()
            self.save()
            self.round()
            self.assertEqual(self.phase(), "cleared")
            self.round(1)
        self.assertEqual([call.args[1] for call in send.call_args_list], ["/clear", loop.line(loop.NEXT, "ada")])
        self.assertIn(f"Read your handoff first: {self.file}", eng.next_task("ada"))

    def test_failed_save_tells_the_lead_once_and_a_later_handoff_proceeds(self):
        self.native_external("agy")
        self.gets("ada", self.add(only=["ada"]))
        with patch("loop.invoke_send", return_value=(False, "send timed out")) as send:
            self.round(150)
            told = [n for n in self.lead_notices() if n["key"].startswith("not typed idle-save ")]
            self.assertEqual([(n["mark"], n["member"], n["helper"]) for n in told], [("NOW", "ada", "lead")])
            self.assertIn("send timed out", told[0]["text"])
            self.assertIn(loop.line(loop.SAVE, "ada"), told[0]["text"])
            self.assertIn("Not sent again", told[0]["text"])
            self.round(10)
            self.round(10)
            send.assert_called_once_with(["answer"], loop.line(loop.SAVE, "ada"), retry_busy=False)
        self.assertEqual(self.lead_notices(), told)
        self.assertEqual(self.phase(), "saving")
        self.now += 1
        self.save()
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            self.round()
            send.assert_called_once_with(["answer"], "/clear", retry_busy=False)
        self.assertEqual(self.phase(), "cleared")
        self.assertEqual(self.lead_notices(), told)

    def test_failed_save_keeps_the_handoff_deadline(self):
        self.native_external("agy")
        self.gets("ada", self.add(only=["ada"]))
        with patch("loop.invoke_send", return_value=(False, "send timed out")) as send:
            self.round(150)
            self.round(149)
            self.assertEqual(self.phase(), "saving")
            self.round(1)
            self.assertEqual(self.phase(), "blocked")
            self.assertEqual(len(self.alerts()), 1)
            send.assert_called_once()

    def test_successful_save_tells_the_lead_nothing(self):
        self.native_external("agy")
        self.gets("ada", self.add(only=["ada"]))
        with patch("loop.invoke_send", return_value=(True, "delivered")):
            self.round(150)
            self.round(10)
        self.assertEqual(self.phase(), "saving")
        self.assertEqual(self.lead_notices(), [])

    def test_opaque_long_busy_turn_starts_clock_when_it_returns_to_idle(self):
        self.native_external("agy", state="busy")
        task = self.add(only=["ada"])
        self.gets("ada", task)
        with patch("loop.invoke_send", return_value=(True, "delivered")) as send:
            self.round()
            self.round(1000)
            self.screen["state"] = "idle"
            self.round()
            self.round(149)
            send.assert_not_called()
            self.round(1)
        send.assert_called_once_with(["answer"], loop.line(loop.SAVE, "ada"), retry_busy=False)

    def test_cold_opaque_wait_preserves_timed_result_and_wait_until_reset(self):
        self.native_external("agy", context_input_tokens=1200)
        task = self.add(only=["ada"])
        self.gets("ada", task)
        log = os.path.join(self.team, "activity.log")
        with open(log, "w") as f:
            f.write("waiting\n")
        wake = lambda name: self.store(timed_wakes={"ada": "timed wake " + name})
        self.store(untils={str(task): dict(id=1, task=task, member="ada", file=log, matches=["matched"],
                                           at=self.now, by=self.now + 1000, pos=os.path.getsize(log))})
        next_line, save_line = loop.line(loop.NEXT, "ada"), loop.line(loop.SAVE, "ada")
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            sent = lambda: [str(call.args[1]) for call in send.call_args_list]
            wake("warm")
            self.round(1)
            send.assert_called_once_with(["answer"], next_line, retry_busy=True)
            self.round(1)                                   # sees the prompt, the wait's clock starts again
            self.round(179)                                 # past the time of an ordinary save
            self.assertEqual(sent(), [next_line])
            wake("due")
            self.round(1)                                   # the compact is due in this round too
            self.assertEqual(sent(), [next_line] * 2)
            self.round(1)
            self.round(179)
            self.assertEqual(sent(), [next_line] * 2)
            self.round(1)
            self.assertEqual(sent(), [next_line] * 2 + ["/compact"])

            self.screen["state"] = "busy"                   # the compact runs
            self.round(5)
            self.screen.update(state="idle", cache_ends=self.now + 600)      # a checkpoint needs a known end
            self.round(5)
            self.assertIn("checkpoint requested", loop.checkpoint(eng.whose, "lead", "ada"))
            self.round(1)
            self.assertEqual(sent()[3:], [save_line])
            wake("pending")
            self.round(1)
            self.assertEqual(self.stored("timed_wakes")["ada"], "timed wake pending")
            self.now += 1
            self.save()
            self.round()
            self.round(1)
            self.assertEqual(sent()[3:], [save_line, "/clear", next_line])
            self.assertFalse(self.stored("untils")[str(task)].get("ended"))
            self.assertIsNone(self.stored("timed_wakes")["ada"])
            with open(log, "a") as f:
                f.write("matched\n")
            self.round(1)
        self.assertEqual(sent()[3:], [save_line, "/clear", next_line, next_line])
        self.assertIn("WAIT ENDED", eng.next_task("ada"))

    def test_codex_percentage_checkpoint_and_interrupted_reset(self):
        self.native_external("codex", context_left=37)
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.round()
        with patch("loop.invoke_send", return_value=(True, "delivered")) as send:
            self.round(300)
            send.assert_called_once_with(["answer"], loop.line(loop.SAVE, "ada"), retry_busy=False)
        self.now += 1
        self.save()
        with patch("loop.invoke_send", side_effect=SystemExit):
            self.round()
        self.assertEqual(self.phase(), "clearing")
        self.screen["context_left"] = 100
        with patch("loop.invoke_send") as send:
            self.round(61)
            self.round(1)
            send.assert_not_called()
        self.assertEqual(self.phase(), "blocked")
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.inbox(), [])

    def save_then_lose_identity(self):
        self.native_external("codex", context_left=37, session="thread", _rotation_process=[7, "born"])
        self.gets("ada", self.add(only=["ada"]))
        self.round()
        with patch("loop.invoke_send", return_value=(True, "delivered")):
            self.round(300)
        self.screen["state"] = "busy"
        self.round(1)
        self.now += 1
        with patch("loop.session_of", return_value={"session": "thread"}):
            self.save()
        del self.screen["session"]
        self.screen["state"] = "idle"
        with patch("loop.invoke_send") as send:
            self.round(3)
            send.assert_not_called()

    def test_a_short_identity_gap_after_a_save_is_checked_again(self):
        self.save_then_lose_identity()
        self.assertEqual((self.phase(), self.alerts()), ("saving", []))
        self.screen["session"] = "thread"
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            self.round(10)
            send.assert_called_once_with(["answer"], "/clear", retry_busy=False)

    def test_an_identity_that_stays_away_blocks_after_the_recheck(self):
        self.save_then_lose_identity()
        with patch("loop.invoke_send") as send:
            self.round(codex_reset.RECHECK - 1)
            self.assertEqual(self.phase(), "saving")
            self.round(1)
            send.assert_not_called()
        self.assertEqual(self.phase(), "blocked")
        self.assertIn("context changed", self.alerts()[0])

    def test_another_process_during_an_identity_gap_is_not_checked_again(self):
        self.save_then_lose_identity()
        self.screen["_rotation_process"] = [8, "later"]
        with patch("loop.invoke_send") as send:
            self.round(1)
            send.assert_not_called()
        self.assertEqual(self.phase(), "blocked")

    def restore_thread(self, **evidence):
        """The thread is readable again. None removes that piece of evidence."""
        self.screen["session"] = "thread"
        for key, value in evidence.items():
            self.screen.pop(key) if value is None else self.screen.update({key: value})
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            self.round(10)
        return [call.args[1] for call in send.call_args_list]

    def test_a_restored_thread_in_another_process_stops(self):
        self.save_then_lose_identity()
        self.assertEqual((self.restore_thread(_rotation_process=[8, "later"]), self.phase()), ([], "blocked"))

    def test_a_restored_thread_without_a_process_waits_for_it(self):
        self.save_then_lose_identity()
        self.assertEqual((self.restore_thread(_rotation_process=None), self.phase()), ([], "saving"))
        self.assertEqual(self.restore_thread(_rotation_process=[7, "born"]), ["/clear"])

    def test_a_process_that_stays_unknown_stops_at_the_first_deadline(self):
        self.save_then_lose_identity()
        self.assertEqual(self.restore_thread(_rotation_process=None), [])
        self.round(codex_reset.RECHECK - 11)
        self.assertEqual(self.phase(), "saving")
        self.round(1)
        self.assertEqual(self.phase(), "blocked")

    def test_evidence_that_returns_after_the_deadline_stops(self):
        self.save_then_lose_identity()
        self.now += codex_reset.RECHECK
        self.assertEqual((self.restore_thread(), self.phase()), ([], "blocked"))

    def test_a_planned_clear_needs_the_original_pane_process_and_thread_at_send(self):
        self.save_then_lose_identity()
        self.screen["session"] = "thread"
        cfg = loop.placed(eng.team())
        with eng.data() as db:
            item = idle_rotation.entry(db, "ada")
            good = dict(loop.value(db, "states")["ada"], session="thread", _rotation_process=[7, "born"])
            key = idle_rotation.CLEAR + item["key"][len(idle_rotation.SAVE):]

            def permits(s, pane=item["pane"]):
                members = {**cfg["members"], "ada": {**cfg["members"]["ada"], "pane": pane}}
                return idle_rotation.permits(db, {**cfg, "members": members}, "ada", s, self.now, loop.CLEAR, key)

            self.assertTrue(permits(good))
            self.assertFalse(permits(good, pane="%9"))
            for change in (dict(_rotation_process=[8, "later"]), dict(_rotation_process=None), dict(session="other")):
                self.assertFalse(permits({**good, **change}), change)

    def test_codex_resumes_from_a_verified_reset_with_the_fixed_line(self):
        self.native_external("codex", context_left=73)
        task = self.add(only=["ada"], machines=["bench"])
        self.gets("ada", task)
        self.round()
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            self.round(300)
            self.now += 1
            self.save()
            self.round()
            self.screen["context_left"] = 100
            self.round(1)
        self.assertEqual([call.args[1] for call in send.call_args_list],
                         [loop.line(loop.SAVE, "ada"), "/clear", loop.line(loop.NEXT, "ada")])
        self.assertEqual(self.used(), {"bench": task})
        self.assertIn(f"Read your handoff first: {self.file}", eng.next_task("ada"))

    def test_unfinished_main_and_side_save_once_then_resume_with_handoff(self):
        main = self.add(machines=["bench"], minutes=30)
        side = self.add(side=True)
        self.gets("ada", main)
        eng.next_task("ada", side)
        before = [self.task(n) for n in (main, side)]
        self.set("ada", used=4000)
        self.round(300)
        self.round(10)
        self.assertEqual(self.typed_to(), [loop.line(loop.SAVE, "ada")])

        self.save()
        self.set("ada", used=4600, asked=self.now - 10)
        self.round()
        self.assertEqual(self.phase(), "clearing")
        self.assertEqual(self.inbox(), [])
        self.round(20)
        self.assertEqual(self.typed_to(), [loop.line(loop.SAVE, "ada"), "/clear"])

        self.set("ada", session="fresh", user_prompt=False)
        self.round(1)
        self.assertEqual(self.typed_to(), [loop.line(loop.SAVE, "ada"), "/clear", loop.line(loop.NEXT, "ada")])
        self.assertTrue(all(isinstance(line, FixedLine) for line in self.typed_to()))
        self.assertEqual([self.task(n) for n in (main, side)], before)
        self.assertEqual(self.used(), {"bench": main})
        self.assertIn(f"Read your handoff first: {self.file}", eng.next_task("ada"))
        self.round(350)
        self.assertEqual(self.typed_to().count("/clear"), 1)

    def test_small_completed_side_uses_direct_report_and_half_ttl(self):
        task = self.add(side=True, only=["ada"])
        self.gets("ada", task)
        self.now += 1
        os.utime(self.file, (self.now, self.now))
        self.done("ada", task)
        self.set("ada", used=100, cache_ends=self.now + 100)
        self.round(49)
        self.assertEqual(self.typed_to(), [])
        self.round(1)
        self.assertEqual(self.typed_to(), ["/clear"])
        self.assertEqual(self.inbox(), [])
        self.set("ada", session="fresh", user_prompt=False)
        self.round(1)
        self.assertEqual(self.phase(), "cleared")
        self.assertTrue(any(f"Your last report: {self.file}" in message for message in self.inbox()))
        self.round(300)
        self.assertEqual(self.typed_to(), ["/clear"])

    def test_expired_without_handoff_blocks_answers_and_timed_wakes_once(self):
        main = self.add(only=["ada"])
        self.gets("ada", main)
        eng.report("ada", main, "QUESTION", "Continue?")
        eng.answer("lead", main, "Continue.")
        with eng.data() as db:
            loop.value(db, "timed_wakes", {"ada": "timed wake result"})
        self.set("ada", ago=301, used=10, cache_ends=self.now)
        self.round()
        self.round(5)
        self.assertEqual(self.phase(), "blocked")
        self.assertEqual(self.typed_to(), [])
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn("no fresh handoff", self.alerts()[0])
        self.set("ada", session="fresh", user_prompt=False)
        self.round()
        self.assertEqual(self.typed_to(), [loop.line(loop.NEXT, "ada")])

    def test_old_file_cannot_authorize_clear_after_save_was_requested(self):
        task = self.add()
        self.gets("ada", task)
        self.set("ada", used=150, cache_ends=self.now + 400)
        self.round(200)
        self.assertEqual(self.phase(), "saving")
        with eng.data() as db:
            loop.value(db, "saved", {"ada": {"at": self.now, "file": self.file, "session": "sess-ada"}})
        self.round(10)
        self.set("ada", used=150, cache_ends=self.now + 390, asked=self.now - 10)
        self.round(100)
        self.assertEqual(self.typed_to(), [loop.line(loop.SAVE, "ada")])
        self.round(90)
        self.assertEqual(self.phase(), "blocked")
        self.assertEqual(self.typed_to(), [loop.line(loop.SAVE, "ada")])

    def test_restored_pending_clear_needs_positive_reset_evidence(self):
        self.add()
        self.set("ada", ago=300, used=200, user_prompt=True, asked=self.now - 301)
        self.save()
        real = self._type_line

        def interrupted(cfg, pane, text, before_enter=None):
            real(cfg, pane, text, before_enter)
            raise RuntimeError("interrupted after Enter")

        with patch("window.type_line", interrupted):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.round()
        self.assertEqual(self.phase(), "clearing")
        self.set("ada", used=10)
        self.round(30)
        self.assertEqual(self.typed_to(), ["/clear"])
        self.assertEqual(self.inbox(), [])
        self.round(31)
        self.round(30)
        self.assertEqual(self.phase(), "blocked")
        self.assertEqual(self.typed_to(), ["/clear"])
        self.assertEqual(len(self.alerts()), 1)

    def test_reset_during_log_wait_preserves_assignment_and_wakes_on_match(self):
        task = self.add(machines=["bench"], minutes=30)
        self.gets("ada", task)
        before = self.task(task)
        by = time.strftime("%H:%M", time.localtime(self.now + 1000))
        eng.until("ada", task, self.file, ["ready marker"], by)
        side = self.add(side=True, only=["ada"])
        cache_ends = self.now + 800
        self.set("ada", used=800, user_prompt=True, cache_ends=cache_ends)
        self.round(599)
        self.assertEqual(self.typed_to(), [])
        self.round(1)
        self.assertEqual(self.typed_to(), ["/compact"])
        self.round(1)
        self.assertEqual(self.typed_to(), ["/compact"])

        self.set("ada", used=300, user_prompt=True, asked=self.now - 1, cache_ends=cache_ends)
        self.round()
        self.assertIn("checkpoint requested", loop.checkpoint(eng.whose, "lead", "ada"))
        self.round()
        self.assertEqual(self.typed_to(), ["/compact", loop.line(loop.SAVE, "ada")])
        handoff = os.path.join(self.team, "handoff.md")
        with open(handoff, "w") as f:
            f.write("Waiting for the marker")
        os.utime(handoff, (self.now, self.now))
        loop.save("ada", handoff)
        self.round()
        self.set("ada", session="fresh", user_prompt=False)
        self.round(1)
        self.assertEqual(self.task(task), before)
        self.assertEqual(self.task(side)["state"], "READY")
        self.assertEqual(self.used(), {"bench": task})
        self.assertEqual(self.typed_to(), ["/compact", loop.line(loop.SAVE, "ada"), "/clear"])
        with open(self.file, "a") as f:
            f.write("\nready marker\n")
        self.round(1)
        self.assertEqual(self.typed_to(), ["/compact", loop.line(loop.SAVE, "ada"), "/clear", loop.line(loop.NEXT, "ada")])
        out = eng.next_task("ada")
        self.assertIn(f"WAIT ENDED: task {task} matched 'ready marker'", out)
        self.assertIn(handoff, out)

    def test_busy_dialog_draft_out_and_hold_take_precedence(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        for state, extra in (("busy", {}), ("waiting", {}), ("idle", {"draft": True})):
            self.set("ada", state, 301, used=800, **extra)
            self.round()
        self.assertEqual(self.typed_to(), [])
        self.edit(task, hold="pause")
        self.set("ada", ago=301, used=800)
        self.round()
        self.assertEqual(self.typed_to(), [loop.line(loop.STOP, "ada")])
        self.configure(out="away")
        self.round(1)
        self.assertEqual(self.typed_to(), [loop.line(loop.STOP, "ada")])

    def test_external_failed_clear_fences_an_already_prepared_answer(self):
        self.configure(state=["probe"], send=["start"], answer_send=["answer"])
        main = self.add(only=["ada"])
        self.gets("ada", main)
        with eng.data() as db:
            eng.store(db, main, "ANSWER", "lead", "Continue.", "")
            eng.note(db, "ada", main, "answer started")
        self.set("ada", used=150, session=None)
        stale_jobs = []
        with patch("loop.run_send", side_effect=lambda job, now, typed: stale_jobs.append(job)):
            self.round()
        self.assertEqual(len(stale_jobs), 1)
        self.now += 300
        os.utime(self.file, (self.now, self.now))
        with eng.data() as db:
            loop.value(db, "saved", {"ada": {"at": self.now, "file": self.file}})
        with patch("loop.invoke_send", return_value=(False, "reset not verified")) as invoke:
            self.round()
            loop.run_send(stale_jobs[0], self.now)
            self.round(1)
        invoke.assert_called_once_with(["answer"], "/clear", retry_busy=False)
        self.assertEqual(self.phase(), "blocked")
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.inbox(), [])

    def test_external_verified_clear_then_fixed_answer_send(self):
        self.configure(state=["probe"], send=["start"], answer_send=["answer"])
        task = self.add(only=["ada"])
        self.gets("ada", task)
        before = self.task(task)
        self.set("ada", used=100, session=None)
        with patch("loop.invoke_send", return_value=(True, "verified")) as invoke:
            stale_jobs = []
            self.now += 120
            with eng.data() as db:
                loop.value(db, "timed_wakes", {"ada": "timed wake result"})
            with patch("loop.run_send", side_effect=lambda job, now, typed: stale_jobs.append(job)):
                self.round()
            self.assertEqual(len(stale_jobs), 1)
            self.round(180)
            os.utime(self.file, (self.now, self.now))
            with eng.data() as db:
                loop.value(db, "saved", {"ada": {"at": self.now, "file": self.file}})
            self.round(1)
            loop.run_send(stale_jobs[0], self.now)
            self.assertEqual(invoke.call_count, 2)
            self.set("ada", session=None)
            self.round(1)
        self.assertEqual([call.args for call in invoke.call_args_list],
                         [(["answer"], loop.line(loop.SAVE, "ada")), (["answer"], "/clear"),
                          (["answer"], loop.line(loop.NEXT, "ada"))])
        self.assertEqual(self.task(task), before)
        self.assertIn(f"Read your handoff first: {self.file}", eng.next_task("ada"))

    def test_empty_session_and_active_timer_do_not_clear(self):
        self.set("ada", ago=600, user_prompt=False)
        self.round()
        self.assertEqual(self.typed_to(), [])
        self.set("ada", ago=600, used=150, user_prompt=True, timer_end=self.now + 1000, asked=self.now - 601)
        self.save()
        self.round()
        self.assertEqual(self.typed_to(), [])
        self.set("ada", ago=601, used=150, asked=self.now - 601)
        self.round(1)
        self.assertEqual(self.typed_to(), ["/clear"])

    def test_lost_identity_while_saving_does_not_trigger_another_reset(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.set("ada", used=100)
        self.round(300)
        self.save()
        self.set("ada", session=None, asked=self.now - 1)
        self.round(1)
        self.assertEqual(self.typed_to(), [loop.line(loop.SAVE, "ada")])
        self.assertEqual(self.phase(), "blocked")
        self.assertEqual(len(self.alerts()), 1)

    def test_different_process_does_not_confirm_interrupted_reset(self):
        self.set("ada", ago=300, used=200, user_prompt=True, asked=self.now - 301,
                 _model_identity=[101, [1, 0], "boot", "%1", "member"])
        self.save()
        self.round()
        self.set("ada", session="fresh", user_prompt=False, _model_identity=[102, [2, 0], "boot", "%1", "member"])
        self.round(61)
        self.assertEqual(self.phase(), "blocked")
        self.assertEqual(self.inbox(), [])


class LiveRotation(Windows):
    def test_native_clear_is_observed_before_resuming(self):
        self.settings(lambda cfg: cfg["members"]["ada"].update(manage_context=True))
        task = self.add(only=["ada"], machines=["bench"])
        self.gets("ada", task)
        self.live()
        self.tmux("send-keys", "-t", self.pane(), "work", "Enter")
        self.assertEqual(self.got(), ["work"])
        self.round(301)
        self.assertEqual(self.got(), ["work", self.line(loop.SAVE)])

        now = time.time()
        os.utime(self.file, (now, now))
        loop.save("ada", self.file)
        self.round()
        self.assertEqual(self.got(), ["work", self.line(loop.SAVE), "/clear"])
        with eng.data() as db:
            self.assertEqual(idle_rotation.entry(db, "ada")["phase"], "clearing")
            self.assertEqual(messages(db, "ada"), [])

        self.round(1)
        self.assertEqual(self.got(), ["work", self.line(loop.SAVE), "/clear", self.line(loop.NEXT)])
        self.assertIn(f"Read your handoff first: {self.file}", eng.next_task("ada"))
        self.assertEqual(self.used(), {"bench": task})
