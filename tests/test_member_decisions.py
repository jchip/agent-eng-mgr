"""Boundaries between the loop, timed work, and individual member decisions."""
import inspect
from unittest.mock import patch

from test_eng import Case, eng
import loop


class MemberDecisions(Case):
    def test_loop_only_adapts_the_decisions(self):
        for hook in (loop.judge, loop.of_member, loop.of_out_member, loop.prepare_timed, loop.of_timed_machine,
                     loop.never_type, loop._can_reserve, loop._blocked_except_time, loop._emit_clear):
            if hook.__module__ == "loop":
                self.assertLessEqual(len(inspect.getsourcelines(hook)[0]), 5, hook.__name__)

    def test_judge_uses_current_member_hooks_and_clock(self):
        cfg = eng.team()
        cfg["members"]["ben"]["out"] = "away"
        states = dict(ada=dict(state="idle"), ben=dict(state="idle"))
        with eng.data() as db, patch("loop.of_member") as active, patch("loop.of_out_member") as away:
            loop.judge(db, cfg, states, 123)
            self.assertEqual(active.call_args.args[2:5], ("ada", states["ada"], 123))
            self.assertEqual(away.call_args.args[2:5], ("ben", states["ben"], 123))

    def decisions(self, db, now, **state):
        events = []
        s = dict(state="idle", since=now - 1, used=0)
        with patch("time.time", return_value=now):
            loop.of_member(db, eng.team(), "ada", {**s, **state}, now, lambda *args: events.append(args))
        return events

    def test_reserved_task_is_delivered_only_when_due(self):
        no = self.add()
        with eng.data() as db:
            eng.put(db, no, not_before=100)     # a reservation copies the task's own time
            loop.value(db, "reservations", {str(no): dict(member="ada", not_before=100)})
            self.assertEqual(self.decisions(db, 99.999), [])
            events = self.decisions(db, 100)
            self.assertEqual([(e[0], e[3], e[-1]) for e in events], [("ACT", no, loop.NEXT)])

    def test_hold_precedes_cache_clear_and_long_timer(self):
        no = self.add()
        self.gets("ada", no)
        self.edit(no, hold="pause")
        with eng.data() as db:
            events = self.decisions(db, 2000, since=100, used=200000, timer_end=5000, cache_ends=2100)
            self.assertEqual([(e[0], e[3], e[-1]) for e in events], [("ACT", no, loop.STOP)])
            self.assertEqual(self.decisions(db, 2000, since=100, state="shell"), [])

    def test_busy_timeout_never_requests_a_new_task(self):
        self.add()
        with eng.data() as db:
            with patch("eng.pick", side_effect=AssertionError("a busy member cannot pick")):
                events = self.decisions(db, 2000, state="busy", wrote=1)
            self.assertEqual([e[:2] for e in events], [("NOW", "stuck ada 1")])
