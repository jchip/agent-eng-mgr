"""Point 6: consolidated lead check-in and batching judgement. Every rule is tested in both directions."""
import json, os, time, unittest
from unittest import mock

from test_eng import Case, eng
from test_loop import Loop
import loop


class Checkin(Loop):
    def notices(self):
        with eng.data() as db:
            return [dict(r) for r in db.execute("SELECT * FROM notice WHERE types IS NULL AND told IS NULL ORDER BY id")]

    def advance_past_lead_quiet(self):
        self.now += loop.LEAD_QUIET + 10

    def test_collecting_is_the_rule_for_done_green_p2_red_and_overtime(self):
        a = self.add(priority=2, minutes=10); self.gets("ada", a)
        self.done("ada", a, "GREEN", "step one")
        self.assertEqual(self.round(), [])                                      # collected, not immediate
        self.done("ada", a, "RED", "minor issue")
        self.assertEqual(self.round(60), [])                                    # P2 RED is collected too
        b = self.add(priority=3, minutes=5); self.gets("ben", b)
        self.assertEqual(self.round(400), [])                                   # overtime is collected
        self.done("ben", b, "DONE", "finished b")
        self.assertEqual(self.round(60), [])                                    # DONE is collected
        # At 30 min from oldest item, one consolidated batch goes out
        got = self.round(loop.LATER)
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0][0], "NOW")
        text = got[0][3]
        self.assertIn("minor issue", text)
        self.assertIn("finished b", text)
        self.assertIn("BATCH ", self.log())

    def test_interruptions_fire_at_once_and_take_whole_batch(self):
        # 1. QUESTION takes collected DONE with it
        a = self.add(priority=2); self.gets("ada", a); self.done("ada", a, "DONE", "done a")
        self.assertEqual(self.round(), [])
        b = self.add(priority=2); self.gets("ben", b); eng.report("ben", b, "QUESTION", "keep old?")
        got = self.round(60)
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0][0], "NOW")
        self.assertIn("decide:", got[0][3])
        self.assertIn("keep old?", got[0][3])
        self.assertIn("know:", got[0][3])
        self.assertIn("done a", got[0][3])
        self.assertEqual(self.round(60), [])                                    # clock restarted, batch empty

        # 2. Priority 1 RED interrupts at once; priority 2 RED does not
        c = self.add(priority=1); self.gets("ada", c); self.done("ada", c, "RED", "p1 broke")
        got = self.round(60)
        self.assertEqual(len(got), 1, got)
        self.assertIn("p1 broke", got[0][3])

        # 3. Open dialog interrupts at once (after REMIND)
        self.set("cleo", "waiting", 110); self.assertEqual(self.round(), [])
        got = self.round(20)
        self.assertEqual(len(got), 1, got)
        self.assertIn("waiting", got[0][3])

        # 4. Stuck member interrupts at once (after STUCK)
        self.set("dora", "busy", 9999, wrote=self.now - loop.STUCK + 10)
        self.assertEqual(self.round(), [])
        got = self.round(20)
        self.assertEqual(len(got), 1, got)
        self.assertIn("nothing written", got[0][3])

    def test_free_member_notifies_at_10_min_and_skips_before(self):
        self.add(level="high")                                                  # cleo can only do low
        self.advance_past_lead_quiet()
        self.set("cleo", "idle", loop.FREE_WAIT - 60)
        self.assertEqual(self.round(), [])
        self.assertIn("SKIP checkin:", self.log())
        got = self.round(70)
        self.assertEqual(len(got), 1, got)
        self.assertIn("give work:", got[0][3])
        self.assertIn("cleo", got[0][3])
        self.assertIn("add a task of level low", got[0][3])

    def test_free_member_skipped_when_work_comes_free_within_15_min(self):
        # Task with not_before in 10 min -> skip; not_before in 20 min -> notify
        a = self.add(level="low")
        with eng.data() as db:
            eng.put(db, a, not_before=self.now + 600)
        self.advance_past_lead_quiet()
        self.set("cleo", "idle", loop.FREE_WAIT + 60)
        self.assertEqual(self.round(), [])
        self.assertIn("SKIP checkin:", self.log())
        with eng.data() as db:
            eng.put(db, a, not_before=self.now + loop.UNBLOCK_SOON + 300)
        got = self.round(60)
        self.assertEqual(len(got), 1, got)
        self.assertIn("cleo", got[0][3])

    def test_free_member_skipped_when_dependency_or_look_due_within_15_min(self):
        a = self.add(level="high", minutes=10); self.gets("ada", a)
        b = self.add(level="low", after=[a])
        self.advance_past_lead_quiet()
        # a is due in ~7 min (< 15 min), so cleo has work coming free soon
        self.set("cleo", "idle", loop.FREE_WAIT + 60)
        self.assertEqual(self.round(), [])
        # Push a's due past 15 min -> now notify
        with eng.data() as db:
            eng.put(db, a, due=self.now + loop.UNBLOCK_SOON + 300)
        got = self.round(60)
        self.assertEqual(len(got), 1, got)
        self.assertIn("cleo", got[0][3])
        self.assertNotIn("unblock", got[0][3])                                  # a runs: nobody can speed it up

    def test_out_member_is_left_alone(self):
        cfg = eng.team(); cfg["members"]["cleo"]["out"] = "away"; eng.config("lead", json.dumps(cfg))
        self.advance_past_lead_quiet()
        self.set("cleo", "idle", loop.FREE_WAIT + 600)
        self.assertEqual(self.round(), [])

    def test_a_free_member_is_told_once_until_another_is_free(self):
        self.add(level="high", only=["ada"], priority=3)
        self.advance_past_lead_quiet()
        self.set("cleo", "idle", loop.FREE_WAIT)
        got = self.round()
        self.assertEqual(len(got), 1, got)
        # Same state 5 min later and 10 min later: told already -> skip. It is no longer told when its wait doubles.
        self.assertEqual(self.round(300), [])
        self.assertIn("was told less than", self.log())
        self.assertEqual(self.round(600), [])
        # Another member becomes free -> one consolidated notice with all free members
        self.set("dora", "idle", loop.FREE_WAIT)
        got = self.round(60)
        self.assertEqual(len(got), 1, got)
        self.assertIn("dora", got[0][3]); self.assertIn("cleo", got[0][3])
        self.assertEqual(self.round(600), [])                                   # both timers refreshed together

    def test_p1_waiting_result_flushes_at_10_min(self):
        a = self.add(priority=2); b = self.add(priority=1, after=[a], only=["ben"])
        self.gets("ada", a); self.done("ada", a, "DONE", "ready for p1")
        self.assertEqual(self.task(b)["state"], "READY")
        self.advance_past_lead_quiet()
        self.assertEqual(self.round(), [])                                      # < 10 min old
        got = self.round(loop.P1_WAIT)
        self.assertEqual(len(got), 1, got)
        self.assertIn("ready for p1", got[0][3])
        self.assertIn(f"priority 1 task {b}", self.log())

    def test_lead_quiet_defers_non_interruption_batch_but_not_interruption(self):
        self.add(level="high")                                                  # lead just added a task
        self.set("cleo", "idle", loop.FREE_WAIT + 60)
        self.assertEqual(self.round(), [])                                      # deferred: lead active
        self.assertIn("lead changed tasks", self.log())
        # After LEAD_QUIET, it goes out
        got = self.round(loop.LEAD_QUIET + 10)
        self.assertEqual(len(got), 1, got)
        # An interruption is NOT deferred by lead activity
        a = self.add(priority=1); self.gets("ada", a); eng.report("ada", a, "QUESTION", "urgent?")
        got = self.round()
        self.assertEqual(len(got), 1, got)
        self.assertIn("urgent?", got[0][3])

    def test_soon_ending_task_waits_once(self):
        a = self.add(level="high", minutes=10); self.gets("ada", a)
        self.advance_past_lead_quiet()
        # Put a due in 2 min (< SOON = 3 min)
        with eng.data() as db:
            eng.put(db, a, due=self.now + 120)
        self.set("cleo", "idle", loop.FREE_WAIT + 60)
        self.assertEqual(self.round(), [])                                      # waits once for task a
        self.assertIn("waiting once", self.log())
        # Next round: already waited once for that task+due -> sends now
        got = self.round(60)
        self.assertEqual(len(got), 1, got)
        self.assertIn("cleo", got[0][3])

    def test_batch_format_has_groups_self_count_and_max_15_lines(self):
        # Record a self-typed action
        t1 = self.add(level="high")
        self.set("ada", "idle", 130)
        self.round()
        with eng.data() as db:
            db.execute("UPDATE notice SET typed = ? WHERE types = 'next'", (self.now,))
        self.gets("ada", t1); self.set("ada", "busy", 0, wrote=self.now)
        # Add several DONE results to test 15-line cap
        for i in range(18):
            t = self.add(f"task {i}", level="medium")
            self.gets("ben", t); self.done("ben", t, "DONE", f"finished item {i}")
            self.round()
        self.advance_past_lead_quiet()
        self.set("cleo", "idle", loop.FREE_WAIT + 60)
        got = self.round()
        self.assertEqual(len(got), 1, got)
        lines = got[0][3].splitlines()
        self.assertLessEqual(len(lines), 15, lines)
        self.assertIn("self:", got[0][3])
        self.assertIn("1", got[0][3])

    def test_bug1_wait_does_not_steal_reports_from_running_loop_batch(self):
        # Running loop (beat fresh, mode != off): wait() must not insert raw reports into notice.
        a = self.add(priority=2); self.gets("ada", a)
        self.round()                                                            # sets fresh beat
        self.done("ada", a, "DONE", "finished a")
        # Simulate one poll of wait(): must not steal report 1 into notice
        b = self.add(priority=2); self.gets("ben", b)
        with mock.patch("time.sleep", side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                loop.wait("lead")
        with eng.data() as db:
            raw = eng.col(db, "SELECT key FROM notice WHERE key LIKE 'report %'")
        self.assertEqual(raw, [], f"wait() stole reports from batch: {raw}")
        # Next round collects DONE into batch (does not flush immediately)
        self.assertEqual(self.round(60), [])
        with eng.data() as db:
            batch = loop.value(db, "batch") or []
        self.assertTrue(any("finished a" in item["text"] for item in batch), batch)
        # QUESTION arrives; wait() does not steal it either; one_round() flushes both together
        eng.report("ben", b, "QUESTION", "need decision?")
        with mock.patch("time.sleep", side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                loop.wait("lead")
        got = self.round(60)
        self.assertEqual(len(got), 1, got)
        self.assertIn("decide:", got[0][3])
        self.assertIn("need decision?", got[0][3])
        self.assertIn("know:", got[0][3])
        self.assertIn("finished a", got[0][3])

    def test_bug2_collected_item_does_not_flush_already_reported_free_member(self):
        # Once free cleo was reported, a single LATER item 60s later must not flush a new check-in.
        a = self.add(level="high"); self.gets("ada", a)
        self.advance_past_lead_quiet()
        self.set("cleo", "idle", loop.FREE_WAIT)
        got1 = self.round()
        self.assertEqual(len(got1), 1, got1)
        self.done("ada", a, "GREEN", "checkpoint 1")
        got2 = self.round(60)
        self.assertEqual(got2, [], f"collected item broke batching: {got2}")

    def test_bug3_truncated_checkin_items_are_in_loop_log(self):
        for i in range(18):
            t = self.add(f"task {i}", level="medium")
            self.gets("ben", t); self.done("ben", t, "DONE", f"finished item {i}")
            self.round()
        self.advance_past_lead_quiet()
        self.set("cleo", "idle", loop.FREE_WAIT + 60)
        got = self.round()
        self.assertEqual(len(got), 1, got)
        self.assertIn("in loop.log", got[0][3])
        lg = self.log()
        for i in range(18):
            self.assertIn(f"finished item {i}", lg)

    def test_small1_p1_waits_ignores_already_running_p1_task(self):
        a = self.add(priority=2); b = self.add(priority=1, after=[a])
        self.gets("ada", a); self.done("ada", a, "DONE", "ready for p1")
        self.assertEqual(self.task(b)["state"], "RUNNING")                      # P1 task b is already RUNNING
        self.advance_past_lead_quiet()
        self.assertEqual(self.round(), [])
        # At P1_WAIT (10 min), must NOT flush early because b is already RUNNING
        self.assertEqual(self.round(loop.P1_WAIT + 10), [])

    def test_small2_coming_free_soon_checks_open_deps_before_not_before(self):
        a = self.add(level="high", minutes=60); self.gets("ada", a)             # due in 60 min (not soon)
        b = self.add(level="low", after=[a])
        with eng.data() as db:
            eng.put(db, b, not_before=self.now + 600)                           # opens in 10 min, but dep a is 60 min away
        self.advance_past_lead_quiet()
        self.set("cleo", "idle", loop.FREE_WAIT + 60)
        got = self.round()
        self.assertEqual(len(got), 1, got)
        self.assertIn("cleo", got[0][3])

    def test_small3_free_claude_member_past_tell_in_shell_reports_real_reason(self):
        self.add(level="high")                                                  # cleo is low only
        self.advance_past_lead_quiet()
        self.set("cleo", "shell", loop.FREE_WAIT + 60)                          # >= TELL (5 min) and >= FREE_WAIT (10 min)
        got = self.round()
        self.assertEqual(len(got), 1, got)
        self.assertIn("cleo", got[0][3])
        self.assertIn("level", got[0][3])
        self.assertNotIn("(shell,", got[0][3])


if __name__ == "__main__":
    unittest.main()
