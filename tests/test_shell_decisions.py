"""One lead decision per long command, with simulated time and private team state."""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from unittest import mock

from test_ctx import FakeLive
from test_eng import ROOT, eng
from test_session_prompts import answer, queued, user
from test_wait_compact_flow import RESTARTED
import dash
import loop
from domain.values import ActionKind, FixedLine
from engine import remote_hub
from lead_wake import LeadWake


class ShellDecisions(FakeLive):
    def start(self, who="ada", **opts):
        task = self.add(only=[who], **opts)
        self.gets(who, task)
        self.set(who, "shell", timer_end=None)
        return task

    def opened(self):
        return [n for n in LeadWake.read_notices("lead") if n["mark"] == "STILL OPEN"]

    def decision(self):
        rows = self.opened()
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def inbox_wake(self):
        return FixedLine(ActionKind.INBOX, "ada", program=eng.__file__, folder=eng.folder())

    def queued(self, prompt, *before):
        path = os.path.join(self.dir, "events.jsonl")
        with open(path, "a") as f:
            for at, record in (*before, (self.now, queued(prompt, commandMode="prompt"))):
                record["timestamp"] = datetime.fromtimestamp(at, timezone.utc).isoformat()
                f.write(json.dumps(record) + "\n")
        step = loop.last_step(path)
        self.assertAlmostEqual(step["asked"], self.now, places=5)
        self.states[eng.team()["members"]["ada"]["pane"]].update(step)

    def restart(self):
        result = subprocess.run([sys.executable, "-c", RESTARTED, os.path.join(ROOT, "eng"),
                                 json.dumps([self.now, self.states, self.fake_server])],
                                capture_output=True, text=True, timeout=10, check=True)
        self.assertEqual(json.loads(result.stdout.splitlines()[-1]), [])

    def test_no_duration_interrupts_once_and_stays_open_across_restart(self):
        task = self.start()
        self.set("ada", "shell", draft=True, timer_end=None)
        self.assertEqual(self.round(loop.STUCK - 1), [])
        self.one(self.round(1), "NOW", None, None, f"decide: ada task {task}:")
        shown = LeadWake.read_notices("lead")
        LeadWake.mark_read(shown)
        self.now += 4 * 3600
        self.states[eng.team()["members"]["ada"]["pane"]]["wrote"] = self.now
        self.restart()
        decision = self.decision()
        self.assertEqual((decision["member"], decision["task"]), ("ada", task))
        self.assertIn("265 min", decision["text"])
        self.assertIn("log", decision["text"])
        self.assertNotIn("answer", decision["text"])
        self.assertEqual([t["id"] for t in dash.snapshot()["lead"]], [task])
        for _ in range(loop.WAIT_ROUNDS + 2):
            self.round(180)
        self.add(only=["ada"], side=True)  # A fitting offer must still leave the draft alone.
        self.round(loop.LATER)
        with eng.data() as db:
            self.assertEqual(LeadWake.waiting_notices(db), (0, None))
        self.assertEqual(len(self.lead_notices()), 1)
        self.assertEqual(self.typed, [])
        self.assertEqual(self.task(task)["state"], "RUNNING")
        self.set("ada", "busy", wrote=self.now)
        self.round()
        self.assertEqual(self.opened(), [])
        self.assertEqual(dash.snapshot()["lead"], [])

    def test_earlier_task_deadline_and_later_limit(self):
        early = self.start(minutes=10)
        late = self.start("ben", minutes=60)
        self.round(480)
        self.set("ada", "shell", timer_end=None)
        self.round(119)
        self.assertEqual(self.opened(), [])
        self.round(1)
        self.assertEqual([n["task"] for n in self.opened()], [early])
        self.round(loop.STUCK - 600)
        self.assertEqual({n["task"] for n in self.opened()}, {early, late})
        self.done("ada", early)
        self.assertEqual([n["task"] for n in self.opened()], [late])

    def test_recovery_before_read_removes_only_the_resolved_decision(self):
        a = self.start()
        b = self.start("ben")
        with eng.data() as db:
            loop.value(db, "wait_hist", {"ada": [1] * loop.WAIT_ROUNDS})
        self.round()
        self.round(loop.STUCK)
        self.set("ada", "busy", wrote=self.now)
        self.round(1)
        text = "\n".join(n["text"] for n in LeadWake.read_notices("lead"))
        self.assertNotIn(f"ada task {a}:", text)
        self.assertIn(f"ben task {b}:", text)
        self.set("ben", "busy", wrote=self.now)
        self.round(1)
        self.assertEqual(LeadWake.read_notices("lead"), [])
        with eng.data() as db:
            self.assertEqual(LeadWake.waiting_notices(db), (0, None))

    def wakes(self):
        with eng.data() as db:
            return LeadWake.waiting_notices(db)[0]

    def fails(self, state="unreadable", **seen):
        """One observation that says nothing about the command."""
        before = dict(self.states[eng.team()["members"]["ada"]["pane"]])
        self.set("ada", state, **seen)
        self.states[eng.team()["members"]["ada"]["pane"]].update(since=None)
        return before

    def test_a_failed_observation_keeps_the_unread_wake_and_never_repeats_a_read_one(self):
        for state, seen in (("unreadable", {}), ("unreadable", dict(presence="offline")), ("gone", {})):
            with self.subTest(state, **seen):
                task = self.start()
                count = len(self.lead_notices())
                self.round(loop.STUCK)
                key = self.decision()["key"]
                for read in (False, True):
                    if read:
                        LeadWake.mark_read(LeadWake.read_notices("lead"))
                    before = self.fails(state, **seen)
                    self.round(15)
                    self.assertEqual((self.wakes(), self.decision()["key"]), (int(not read), key))
                    self.restart()
                    self.assertEqual(self.wakes(), int(not read))
                    self.states[eng.team()["members"]["ada"]["pane"]] = before
                    self.round(15)
                    self.assertEqual((self.wakes(), self.decision()["key"]), (int(not read), key))
                self.assertEqual(len(self.lead_notices()), count + 1)
                self.done("ada", task)

    def remote(self):
        """A remote member through the real hub. It reports no time for its state."""
        cfg = eng.team()
        cfg["members"]["ada"].pop("pane")
        cfg["remotes"] = {"box": dict(host="sample", members={"ada": ["next"]})}
        eng.config("lead", json.dumps(cfg))
        look = mock.patch("loop.look", lambda m, seat: dict(m["remote"]) if "remote" in m else self.states.get(m["pane"]))
        look.start()
        self.addCleanup(look.stop)
        self.dials = 0
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.connect()
        return task

    def connect(self, name="box"):
        self.dials += 1
        self.link = remote_hub.Link(name, eng.team()["remotes"], eng.data, {}, lambda message: None, now=lambda: self.now)
        self.link.receive(dict(type="hello", version=remote_hub.remote.VERSION, journal="a" * 32, run="b" * 32, boot=1, dial=self.dials,
                               members={"ada": dict(session="one", actions=["next"], last=0)}))

    def reports(self, later, state="shell", session="one"):
        """The member reports this state every minute."""
        while later > 0:
            step = min(later, 60)
            later -= step
            self.now += step
            self.link.receive(dict(type="status", who="ada", state=state, session=session))
            self.round()

    def drops(self, away):
        self.link.close()
        for _ in range(away // 15):
            self.round(15)

    def reconnects(self, away, read):
        self.remote()
        self.reports(loop.STUCK + 60)
        key, at = self.decision()["key"], self.decision()["at"]
        if read:
            LeadWake.mark_read(LeadWake.read_notices("lead"))
        self.drops(away)
        self.connect()
        self.round()        # connected, but no state yet
        for later in (15, loop.STUCK + 60):
            self.reports(later)
            self.assertEqual((self.decision()["key"], self.decision()["at"]), (key, at))
            alerts = [n for n in self.lead_notices() if "without aem until" in n["text"]]
            self.assertEqual(sum(n["told"] is None for n in alerts), int(not read))
            if read or away < remote_hub.GRACE:     # the notice of a lost member may carry an unread one along
                self.assertEqual(len(alerts), 1)
        self.reports(15, "busy")
        self.assertEqual(self.opened(), [])

    def test_a_remote_reconnect_keeps_an_unread_wake(self):
        self.reconnects(30, False)

    def test_a_remote_reconnect_repeats_no_read_wake(self):
        self.reconnects(30, True)

    def test_a_lost_remote_that_returns_keeps_an_unread_wake(self):
        self.reconnects(remote_hub.GRACE + 30, False)

    def test_a_lost_remote_that_returns_repeats_no_read_wake(self):
        self.reconnects(remote_hub.GRACE + 30, True)

    def test_short_disconnects_do_not_postpone_the_first_decision(self):
        self.remote()
        self.reports(60)
        for _ in range(4):
            self.reports(300)
            self.drops(30)
            self.connect()
        self.reports(loop.STUCK - 4 * 330 - 15)
        self.assertEqual(self.opened(), [])
        self.reports(15)
        self.decision()

    def rearms(self, drop=True, **change):
        self.remote()
        self.reports(loop.STUCK + 60)
        old = self.decision()["key"]
        LeadWake.mark_read(LeadWake.read_notices("lead"))
        if drop:
            self.drops(30)
            self.connect()
        self.reports(15, **change)
        session = change.get("session", "one")
        self.reports(loop.STUCK - 15, session=session)
        self.assertEqual(self.opened(), [])
        self.reports(75, session=session)
        self.assertNotEqual(self.decision()["key"], old)

    def test_a_new_session_after_a_reconnect_starts_a_new_clock(self):
        self.rearms(session="two")

    def test_a_new_session_on_the_same_connection_starts_a_new_clock(self):
        self.rearms(drop=False, session="two")

    def rebinds(self, change):
        """The same session name behind another binding is another command."""
        self.remote()
        self.reports(loop.STUCK + 60)
        old = self.decision()["key"]
        self.link.close()
        cfg = eng.team()
        change(cfg["remotes"])
        eng.config("lead", json.dumps(cfg))
        self.connect(*cfg["remotes"])
        self.reports(15)
        self.assertEqual((self.wakes(), self.opened()), (0, []))
        self.reports(loop.STUCK - 15)
        self.assertEqual(self.opened(), [])
        self.reports(75)
        self.assertNotEqual(self.decision()["key"], old)
        self.assertEqual(self.wakes(), 1)

    def test_another_host_starts_a_new_clock(self):
        self.rebinds(lambda remotes: remotes["box"].update(host="second"))

    def test_another_connector_starts_a_new_clock(self):
        self.rebinds(lambda remotes: remotes.update(crate=remotes.pop("box")))

    def test_a_busy_report_after_a_reconnect_starts_a_new_clock(self):
        self.rearms(state="busy")

    def test_an_idle_report_after_a_reconnect_starts_a_new_clock(self):
        self.rearms(state="idle")

    def test_recovery_after_a_failed_observation_retires_the_unread_wake(self):
        for state in ("busy", "idle"):
            with self.subTest(state):
                task = self.start()
                self.round(loop.STUCK)
                self.fails()
                self.round(15)
                self.assertEqual(self.wakes(), 1)
                self.set("ada", state, wrote=self.now)
                self.round(15)
                self.assertEqual((self.wakes(), self.opened()), (0, []))
                self.done("ada", task)

    def clears(self, declare):
        """The wait ends for another reason while the member can't be read."""
        task = self.start()
        self.round(loop.STUCK)
        self.fails()
        self.round(15)
        self.assertEqual(self.wakes(), 1)
        declare(task, time.strftime("%H:%M", time.localtime(self.now + 2400)))
        self.round(15)
        self.assertEqual((self.wakes(), self.opened()), (0, []))

    def test_a_log_wait_clears_it_during_failed_observations(self):
        self.clears(lambda no, end: eng.until("ada", no, os.path.join(self.dir, "result"), ["done"], end))

    def test_an_approved_wait_clears_it_during_failed_observations(self):
        self.clears(lambda no, end: eng.idle_ok("lead", "ada", end, "known wait"))

    def test_a_later_start_clears_it_during_failed_observations(self):
        self.clears(lambda no, end: self.edit(no, not_before=end))

    def test_a_hold_clears_it_during_failed_observations(self):
        self.clears(lambda no, end: self.edit(no, hold="wait"))

    def test_failed_observations_alone_open_no_decision(self):
        self.start()
        self.round(loop.STUCK - 60)
        self.fails()
        self.round(120)
        self.assertEqual(self.opened(), [])

    def test_another_checkin_before_recovery_keeps_only_unrelated_events(self):
        self.start()
        self.round(loop.STUCK)
        with eng.data() as db:
            loop.collect_batch(db, [loop.notice("NOW", "another", None, None, "other event", "lead")], self.now)
        self.round(1)
        pending = [n for n in self.lead_notices() if n["told"] is None]
        self.assertEqual(len(pending), 1)
        self.assertIn("without aem until", pending[0]["text"])
        self.set("ada", "busy", wrote=self.now)
        self.round(1)
        text = "\n".join(n["text"] for n in LeadWake.read_notices("lead"))
        self.assertIn("other event", text)
        self.assertNotIn("without aem until", text)

    def test_later_prompt_starts_a_new_wait_even_if_shell_time_is_unchanged(self):
        self.start()
        self.round(loop.STUCK)
        LeadWake.mark_read(LeadWake.read_notices("lead"))
        self.set("ada", "shell", loop.STUCK, asked=self.now, timer_end=None)
        self.round(loop.STUCK - 1)
        self.assertFalse(self.opened())
        self.round(1)
        self.assertEqual(len(self.opened()), 1)
        self.assertEqual(len(self.lead_notices()), 2)

    def test_replacement_session_cannot_inherit_an_old_shell_clock(self):
        self.start(minutes=5)
        self.round(300)
        LeadWake.mark_read(LeadWake.read_notices("lead"))
        self.set("ada", "shell", 300, session="fresh", session_started_at=self.now, timer_end=None)
        self.round(299)
        self.assertFalse(self.opened())
        self.round(1)
        self.assertEqual(len(self.opened()), 1)
        self.assertEqual(len(self.lead_notices()), 2)

    def test_declared_log_timer_and_idle_are_exempt(self):
        task = self.start()
        self.start("ben")
        self.start("cleo")
        end = time.strftime("%H:%M", time.localtime(self.now + 2400))
        eng.until("ada", task, os.path.join(self.dir, "result"), ["done"], end)
        self.set("ben", "shell", timer_end=self.now + 2400)
        eng.idle_ok("lead", "cleo", end, "known wait")
        self.round(loop.STUCK)
        self.assertFalse(self.opened())
        self.assertNotIn("without aem until", str(self.lead_notices()))

    def test_new_command_rearms_and_reassignment_clears(self):
        first = self.start()
        self.round(loop.STUCK)
        old = self.decision()
        LeadWake.mark_read(LeadWake.read_notices("lead"))
        self.set("ada", "shell", timer_end=None)
        self.round(1)
        self.assertFalse(self.opened())
        self.round(loop.STUCK - 1)
        new = self.decision()
        self.assertNotEqual(old["key"], new["key"])
        self.assertEqual(len(self.lead_notices()), 2)
        self.edit(first, state="WAITS")
        self.edit(first, state="READY")
        self.gets("ada", first)
        self.round(1)
        self.assertFalse(self.opened())
        self.round(loop.STUCK - 1)
        again = self.decision()
        self.assertNotEqual(new["key"], again["key"])

    def test_latest_handout_owns_the_command(self):
        main = self.start()
        self.round(loop.STUCK)
        self.assertEqual([n["task"] for n in self.opened()], [main])
        side = self.add(only=["ada"], side=True)
        self.assertIn(f"Task {side} ", eng.next_task("ada"))
        self.set("ada", "shell", timer_end=None)
        self.round()
        self.assertFalse(self.opened())
        self.round(loop.STUCK)
        self.assertEqual([n["task"] for n in self.opened()], [side])
        self.gets("ada", main)
        self.round()
        self.assertFalse(self.opened())

    def test_side_offer_keeps_open_wait_until_pickup(self):
        main = self.start()
        for _ in range(loop.STUCK // 60 + 1):
            self.round(60)
        decision = self.decision()
        self.assertEqual(decision["task"], main)
        inbox = self.inbox_wake()
        self.assertEqual(self.typed_to(), [inbox])
        LeadWake.mark_read(LeadWake.read_notices("lead"))
        side = self.add(only=["ada"], side=True)
        self.round(60)
        commands = self.typed_to()
        self.assertEqual(commands, [inbox, loop.line(loop.NEXT, "ada")])
        self.now += 2
        self.queued(commands[1])
        self.round(15)
        self.assertEqual(self.typed_to(), commands)
        self.assertEqual(self.decision()["key"], decision["key"])
        self.assertEqual(len(self.lead_notices()), 1)
        self.now += loop.STUCK
        self.restart()
        self.assertEqual(self.decision()["key"], decision["key"])
        self.assertEqual(sum("without aem until" in n["text"] for n in self.lead_notices()), 1)
        self.assertEqual(self.task(side)["state"], "READY")
        self.assertIn(f"Task {side} ", eng.next_task("ada"))
        self.assertFalse(self.opened())

    def test_queued_side_offer_before_threshold_and_real_prompt_after(self):
        self.now = int(self.now)
        main = self.start()
        self.now += 3
        self.set("ada", "shell", 3, asked=self.now, timer_end=None)  # Earlier prompt outside the next tail.
        self.add(only=["ada"], side=True)
        with eng.data() as db:
            loop.value(db, "wait_hist", {"ada": [1] * loop.WAIT_ROUNDS})
        self.round(loop.STUCK - 60)
        offer = self.typed_to()[0]
        self.queued([dict(type="text", text=f"(example) {offer}")])
        self.round(59)
        self.assertFalse(self.opened())
        self.round(1)
        self.assertEqual(self.decision()["task"], main)
        self.queued("check the result of " + offer)
        self.round(1)
        self.assertFalse(self.opened())
        self.round(loop.STUCK - 1)
        self.assertEqual(self.decision()["task"], main)

    def test_queued_next_must_match_team_member_and_session(self):
        self.start()
        offer = loop.line(loop.NEXT, "ada")
        for prompt in (loop.line(loop.NEXT, "ben"), offer.replace(" --from", "/other --from"), offer):
            self.round(loop.STUCK)
            self.decision()
            if prompt == offer:
                self.set("ada", "shell", loop.STUCK, session="fresh", timer_end=None)
            self.queued(prompt)
            self.round(1)
            self.assertFalse(self.opened())

    def test_prompt_before_offer_in_one_observation_prevents_early_alert(self):
        self.now = int(self.now)
        main = self.start()
        side = self.add(only=["ada"], side=True)
        with eng.data() as db:
            loop.value(db, "wait_hist", {"ada": [1] * loop.WAIT_ROUNDS})
        self.round(loop.STUCK - 60)
        self.now += 3
        self.queued(self.typed_to()[0], (self.now - 1, queued("check the log", commandMode="prompt")))
        self.round(57)
        self.assertFalse(self.opened())
        self.assertFalse(self.lead_notices())
        self.round(loop.STUCK - 59)
        self.assertFalse(self.opened())
        self.round(1)
        self.assertEqual(self.decision()["task"], main)
        self.assertEqual(self.task(side)["state"], "READY")

    def test_prompt_before_offer_in_one_observation_clears_old_alert(self):
        self.now = int(self.now)
        self.start()
        self.round(loop.STUCK)
        old = self.decision()
        inbox = self.inbox_wake()
        self.assertEqual(self.typed_to(), [inbox])
        LeadWake.mark_read(LeadWake.read_notices("lead"))
        side = self.add(only=["ada"], side=True)
        with eng.data() as db:
            loop.value(db, "wait_hist", {"ada": [1] * loop.WAIT_ROUNDS})
        self.round(60)
        commands = self.typed_to()
        self.assertEqual(commands, [inbox, loop.line(loop.NEXT, "ada")])
        self.now += 3
        self.queued(commands[1], (self.now - 1, user("check the log")))
        self.round(1)
        self.assertFalse(self.opened())
        self.assertFalse(dash.snapshot()["lead"])
        self.assertEqual(self.typed_to(), commands)
        self.round(loop.STUCK - 2)
        new = self.decision()
        self.assertNotEqual(new["key"], old["key"])
        self.assertEqual(new["at"], self.now - loop.STUCK)
        self.assertEqual(self.task(side)["state"], "READY")
        self.assertEqual(self.typed_to(), [*commands, inbox])

    def test_repeated_offers_keep_latest_prompt_past_the_spin_window(self):
        self.now = int(self.now)
        self.start()
        self.round(1)
        self.now += loop.STUCK
        offer = loop.line(loop.NEXT, "ada")
        at = self.now - loop.SPIN_WINDOW - loop.SPIN_TURN - 5
        self.queued(offer, (at - 10, user("first")), (at, user("second")),
                    (at + 1, queued(offer)), (at + 2, answer()),
                    (at + 3, user([dict(type="tool_result")])), (at + 4, queued("/compact")))
        self.round(at + loop.STUCK - self.now - 1)
        self.assertFalse(self.opened())
        self.round(1)
        self.assertEqual(self.decision()["at"], at)
