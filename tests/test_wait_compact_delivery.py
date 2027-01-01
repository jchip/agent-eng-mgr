"""Deliver a planned wait compaction once, with a mocked wait policy, fake panes and a controlled clock."""
import time
from unittest.mock import patch

from test_ctx import FakeLive
from test_eng import eng
import loop
from engine import idle_rotation
from engine.eligibility import WAIT_COMPACT, uses_send
from store import loop_activity, loop_notices

KEY = WAIT_COMPACT + "ada 1 7"


class Base(FakeLive):
    def setUp(self):
        super().setUp()
        self.live, self.keys, self.asked = True, [KEY], []
        real = idle_rotation.permits

        def permits(db, cfg, who, s, now, what, key):
            if not key.startswith(WAIT_COMPACT):
                return real(db, cfg, who, s, now, what, key)
            self.asked.append(s)
            return self.live(len(self.asked)) if callable(self.live) else self.live

        def decide(member):
            for key in self.keys if member.who == "ada" else ():
                what, task = (loop.COMPACT, None) if key.startswith(WAIT_COMPACT) else (loop.NEXT, self.task_id)
                member.tell("ACT", key, "ada", task, "planned", what)

        for target, new in (("engine.idle_rotation.permits", permits), ("engine.member_decisions.Member.decide", decide),
                            ("loop.tops", lambda seat: {}), ("window.carriers", lambda seat: {"%1": {"ada"}})):
            p = patch(target, new)
            p.start()
            self.addCleanup(p.stop)
        self.task_id = self.add(only=["ada"])
        self.gets("ada", self.task_id)
        self.see()

    def watch(self):
        # The mocked delivery policy does not register the wait seen by the task observer.
        by = time.strftime("%H:%M", time.localtime(self.now + 2 * 3600))
        eng.until("ada", self.task_id, self.file, ["finished"], by)

    def see(self, state="idle", **more):
        self.set("ada", state, 1500, **{"used": 40_000, "cache_ends": self.now + 900, **more})

    def notice(self, key=KEY):
        with eng.data() as db:
            row = loop_notices.by_key(db, key)
            return dict(row) if row else None

    def configure(self, **options):
        cfg = eng.team()
        cfg["members"]["ada"].update(options)
        eng.config("lead", eng.json.dumps(cfg))
        with eng.data() as db:
            loop.value(db, "tmux", self.fake_server)


class NativePane(Base):
    def test_one_compact_without_task_change_or_later_notice(self):
        self.watch()
        before = self.task(self.task_id)
        for later in (0, 60, 400, 4000):                # small context, and long before the cache ends
            self.round(later)
        self.assertEqual(self.typed_to(), ["/compact"])
        self.assertEqual(self.lead_notices(), [])
        self.assertEqual(self.task(self.task_id), before)

    def test_a_later_wait_gets_its_own_compact(self):
        self.watch()
        self.round()
        self.keys = [WAIT_COMPACT + "ada 1 8"]
        self.round(600)
        self.assertEqual(self.typed_to(), ["/compact"] * 2)
        self.assertEqual(self.lead_notices(), [])

    def test_the_wait_is_checked_before_typing_and_before_enter(self):
        for stops_at in (1, 2, 3):
            with self.subTest(stops_at=stops_at):
                self.asked.clear()
                self.live = lambda n: n < stops_at
                self.round()
                self.assertEqual(len(self.asked), stops_at)
                self.assertEqual(self.typed_to(), [])
                self.assertIsNone(self.notice()["typed"])
        self.assertEqual(self.lead_notices(), [])

    def test_a_changed_pane_gets_nothing(self):
        seen = dict(self.states["%1"])
        for change in ({"state": "busy"}, {"state": "waiting"}, {"session": "other"}, {"since": self.now}):
            with self.subTest(change=change), patch("loop.look", lambda m, seat: {**seen, **change}):
                with eng.data() as db:
                    if not loop_notices.exists(db, KEY):
                        loop_notices.insert(db, self.now, dict(mark="ACT", key=KEY, member="ada", task=None, text="planned", helper="", types=loop.COMPACT))
                    self.assertEqual(loop.act(db, eng.team(), None, seen, KEY), [])
        self.assertEqual(self.typed_to(), [])

    def test_out_and_an_expired_cache_block_it(self):
        self.see(cache_ends=self.now)
        self.round()
        self.configure(out="away")
        self.see()
        self.round()
        self.assertEqual(self.typed_to(), [])

    def test_a_real_wake_goes_first(self):
        eng.report("ada", self.task_id, "QUESTION", "which one?")
        eng.answer("lead", self.task_id, "the first")
        with eng.data() as db:
            wake = loop_activity.answer_for(db, self.task_id, "ada")["key"]
        self.keys = [KEY, wake]
        self.round()
        self.assertEqual(self.typed_to(), [loop.line(loop.NEXT, "ada")])
        self.assertIsNone(self.notice()["typed"])

    def test_the_older_compact_keeps_its_own_limits(self):
        old = "compact ada 1 sess-ada"
        for used, left in ((40_000, 300), (200_000, 900)):
            state = dict(self.states["%1"], used=used, cache_ends=self.now + left)
            self.states["%1"] = state
            with eng.data() as db:
                loop_notices.insert(db, self.now, dict(mark="ACT", key=old, member="ada", task=self.task_id, text="planned", helper="", types=loop.COMPACT))
                loop.act(db, eng.team(), None, state, old)
        self.assertEqual(self.typed_to(), [])


class ManagedSender(Base):
    def setUp(self):
        super().setUp()
        self.configure(state=["probe"], send=["start"], answer_send=["answer"], manage_context=True)
        p = patch("loop.invoke_send", return_value=(True, "sent"))
        self.send = p.start()
        self.addCleanup(p.stop)

    def test_one_fixed_line_through_answer_send(self):
        self.watch()
        before = self.task(self.task_id)
        for later in (0, 60, 400, 4000):
            self.round(later)
        self.send.assert_called_once_with(["answer"], "/compact", retry_busy=True)
        self.assertEqual((self.typed, self.lead_notices()), ([], []))
        self.assertEqual(self.task(self.task_id), before)
        self.keys = [WAIT_COMPACT + "ada 1 8"]
        self.see()
        self.round()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.lead_notices(), [])

    def test_a_crash_during_the_send_never_sends_twice(self):
        seen = []

        def crash(*args, **options):
            seen.append(self.notice()["typed"])
            raise RuntimeError("stopped")

        self.send.side_effect = crash
        with patch("threading.excepthook"):
            self.round()
        self.assertIsNotNone(seen[0])
        self.send.side_effect = None
        self.round(60)
        self.round(400)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.lead_notices(), [])

    def test_busy_is_tried_again_and_a_failure_is_not(self):
        self.send.return_value = (None, "busy")
        self.round()
        self.assertIsNone(self.notice()["typed"])
        self.assertEqual(self.lead_notices(), [])
        self.send.return_value = (False, "timed out")
        for later in (5, 60, 400):
            self.round(later)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual([n["key"] for n in self.lead_notices()], [f"not typed {KEY}"])

    def job(self):
        self.see()
        with eng.data() as db:
            loop_notices.insert(db, self.now, dict(mark="ACT", key=KEY, member="ada", task=None, text="planned", helper="", types=loop.COMPACT))
            job, notices = loop.prepare_send(db, eng.team(), self.states["%1"], KEY)
        self.assertEqual(notices, [])
        return job

    def test_a_prepared_send_is_checked_again(self):
        seen = dict(self.states["%1"])
        for change in ({"state": "busy"}, {"draft": True}, {"dialog": True}, {"session": "other"}, {"since": self.now}):
            with self.subTest(change=change):
                job = self.job()
                self.states["%1"] = {**seen, **change}
                loop.run_send(job, self.now)
        job = self.job()
        self.live = False                               # the wait ended, or the member opted out
        loop.run_send(job, self.now)
        self.live = True
        job = self.job()
        self.now += 900                                 # the cache is gone
        loop.run_send(job, self.now)
        self.now -= 900
        job = self.job()
        self.edit(self.task_id, hold="pause")
        loop.run_send(job, self.now)
        self.send.assert_not_called()
        self.assertIsNone(self.notice()["typed"])
        self.assertEqual(self.lead_notices(), [])

    def test_two_prepared_copies_send_once(self):
        first, second = self.job(), self.job()
        loop.run_send(first, self.now)
        loop.run_send(second, self.now)
        self.assertEqual(self.send.call_count, 1)

    def test_only_a_managed_member_with_both_commands_uses_the_sender(self):
        both = dict(send=["start"], answer_send=["answer"])
        for agent in ("claude", "codex", "agy"):
            self.assertTrue(uses_send(dict(both, agent=agent, manage_context=True), loop.COMPACT))
            self.assertFalse(uses_send(dict(both, agent=agent), loop.COMPACT))
            self.assertFalse(uses_send(dict(send=["start"], agent=agent, manage_context=True), loop.COMPACT))
