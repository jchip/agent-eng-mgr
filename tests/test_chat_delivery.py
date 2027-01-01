"""Round integration with the real inbox and simulated terminal and command senders."""
from contextlib import closing
from pathlib import Path
import subprocess
import time
from unittest.mock import patch

from test_eng import Case, eng
from agents import session_delivery
from domain.notice import notice
from domain.values import ActionKind, FixedLine
from engine import chat, chat_delivery, chat_wake, send_claims
from engine.delivery_workers import DeliveryWorkers
from store import loop_notices
from store.state import value
import loop


PIN = ["10", "20"]
BODY = "private text /clear"


class Inbox(Case):
    def stub(self, target, **kwargs):
        p = patch(target, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        super().setUp()
        self.cfg = cfg = eng.team()
        cfg["meta"].update(lead_panes={"lead": "%0"}, lead_agents={"lead": "codex"})
        cfg["members"] = {}
        for i, agent in enumerate(("claude", "codex", "agy"), 1):
            who = "worker" + str(i)
            member = dict(agent=agent, name=who, levels=cfg["levels"], group="group", pane="%" + str(i))
            if agent != "claude":
                member.update(send=["send", who, "{pane}"], answer_send=["answer", who, "{pane}"])
            cfg["members"][who] = member
        eng.write(cfg)
        with eng.data() as db:
            value(db, "mode", "live")
            value(db, "tmux", PIN)
        self.probes()

    def probes(self):
        self.server = self.stub("window.server", return_value=PIN)
        self.stub("window.seats", return_value=lambda pid: (None, 0))
        self.stub("window.tmux", side_effect=self.tmux)
        self.stub("loop.signs", return_value=({}, {"%8": {"worker2"}, "%9": {"worker3"}}))
        self.stub("loop.read_timer", return_value=None)
        self.stub("loop.read_lead_context", return_value={})
        self.stub("loop.agy_model.reading", return_value=None)
        self.stub("loop.of_jams", return_value=[])
        self.judge = self.stub("loop.judge", return_value=[])
        self.lead_step = self.stub("lead_wake.LeadWake.step", return_value=False)
        self.stub("lead_wake.process_started", return_value=[1, 2])
        self.stub("lead_wake.sessions", return_value=[])
        self.stub("loop.claude", side_effect=lambda pane, seat: self.idle(pane))
        self.codex = self.stub("loop.codex_state", side_effect=lambda cfg, pane: self.idle(pane))
        self.agy = self.stub("loop.agy_state", side_effect=lambda cfg, pane: self.idle(pane))
        for name in ("codex", "agy"):
            self.stub("agents.member_probe." + name + "_state", side_effect=lambda tmux, cfg, pane, **kw: self.idle(pane))
        self.send = self.stub("loop._run_cmd", return_value=(0, "", "", None))
        self.typed = self.stub("window.type_line", side_effect=self.type_line)
        self.external = self.stub("agents.lead_input.send", return_value="sent")

    def idle(self, pane):
        return dict(state="idle", used=0, since=None, session="session" + pane[1:])

    def tmux(self, cfg, cmd, *words):
        if cmd == "list-panes":
            return "10 20 %0 0"
        if cmd == "display-message":
            return "123 0 " + cfg["meta"]["lead_agents"]["lead"] + " 100"
        if cmd == "capture-pane":
            return ""
        raise AssertionError(cmd)

    def type_line(self, cfg, pane, line, *, before_enter):
        before_enter()

    def post(self, *recipients):
        with eng.data() as db:
            for target in recipients:
                sender = "worker1" if target == "lead" else "lead"
                chat.run(db, self.cfg, sender, "dm", target=target, body=BODY)

    def outcomes(self):
        with eng.data() as db:
            return {who: entry["status"] for who, entry in (value(db, chat_wake.STATE) or {}).items()}

    def fixed(self, who):
        return FixedLine(ActionKind.INBOX, who, program=str(Path(eng.__file__).resolve()), folder=eng.folder())

    def test_round_delivers_only_fixed_lines_to_prepared_targets(self):
        self.post("lead", *self.cfg["members"])
        loop.one_round()
        self.assertEqual(self.outcomes(), dict.fromkeys(["lead", *self.cfg["members"]], "sent"))
        self.assertEqual(self.typed.call_args.args[1:], ("%1", self.fixed("worker1")))
        self.assertEqual(self.external.call_args.args[:4], ("codex", self.fixed("lead"), "lead", "inbox"))
        self.assertEqual([call.args[:2] for call in self.send.call_args_list], [
            (["answer", "worker2", "%8"], self.fixed("worker2") + "\n"),
            (["answer", "worker3", "%9"], self.fixed("worker3") + "\n")])
        self.assertEqual(self.codex.call_args.args[1], "%8")
        self.assertEqual(self.agy.call_args.args[1], "%9")
        loop.one_round()
        self.assertEqual((self.send.call_count, self.typed.call_count, self.external.call_count), (2, 1, 1))
        with eng.data() as db:
            self.assertEqual(chat.run(db, self.cfg, "worker1", "inbox")["conversations"][0]["unread"], 1)

    def test_lead_session_and_external_lead_sender(self):
        self.cfg["meta"]["lead_agents"]["lead"] = "claude"
        eng.write(self.cfg)
        self.post("lead")
        loop.one_round()
        self.assertEqual(self.outcomes(), {"lead": "sent"})
        self.assertEqual(self.typed.call_args.args[1:], ("%0", self.fixed("lead")))
        self.cfg["meta"]["lead_agents"]["lead"] = "agy"
        eng.write(self.cfg)
        self.post("lead")
        loop.one_round()
        self.assertEqual(self.external.call_args.args[:4], ("agy", self.fixed("lead"), "lead", "inbox"))
        self.assertEqual(self.typed.call_count, 1)

    def test_task_attempt_and_lead_wake_take_priority_for_one_round(self):
        self.judge.return_value = [notice("ACT", "pending", "worker1", None, "pending", "lead", "next")]
        act = self.stub("loop.act", return_value=[])
        self.lead_step.return_value = True
        self.post("worker1", "worker2", "lead")
        loop.one_round()
        act.assert_called_once()
        self.assertEqual(self.outcomes(), {"worker2": "sent"})
        self.external.assert_not_called()
        self.typed.assert_not_called()
        self.lead_step.return_value = False
        self.judge.return_value = []
        loop.one_round()
        self.assertEqual(self.outcomes(), {"worker1": "sent", "worker2": "sent", "lead": "sent"})

    def side_offer_and_dm(self, run):
        who = "worker1"
        side = self.add(only=[who], side=True)
        key = f"side {who} {side}"
        self.judge.return_value = [notice("ACT", key, who, side, "side task fits", "", "next")]
        next_line = loop.line(loop.NEXT, who)
        since = time.time() - 60

        def lines():
            return [call.args[2] for call in self.typed.call_args_list]

        with patch.object(loop.claude, "side_effect", lambda pane, seat: dict(self.idle(pane), since=since)):
            self.post(who)
            run()
            self.assertEqual(lines(), [next_line])
            self.assertEqual(self.outcomes(), {})
            with eng.data() as db:
                saved = loop_notices.by_key(db, key)
                self.assertIsNotNone(saved["typed"])
                send_claims.arm(db, saved, "example")
            run()
            self.assertEqual(lines(), [next_line])
            with eng.data() as db:
                send_claims.release(db, saved, "example")
                loop_notices.mark_typed(db, saved["id"], time.time() - loop.TELL - 1)
            run()
            self.assertEqual(lines(), [next_line, self.fixed(who)])
            self.assertEqual(self.outcomes(), {who: "sent"})
            with eng.data() as db:
                self.assertTrue(loop_notices.exists(db, f"not typed {key}"))
            run()
            self.assertEqual(lines(), [next_line, self.fixed(who)])
            self.assertEqual(self.task(side)["state"], "READY")

    def test_a_sent_side_offer_does_not_block_a_lead_dm(self):
        self.side_offer_and_dm(loop.one_round)

    def test_worker_releases_a_sent_side_offer_before_waking_for_a_lead_dm(self):
        with loop._service() as channel, closing(DeliveryWorkers()) as workers:
            self.side_offer_and_dm(lambda: self.worker_round(channel, workers))

    def worker_round(self, channel, workers):
        observation, apply = loop._start_observation(channel, None, workers)
        apply(observation.result(timeout=5))
        while workers.active():
            workers.ready.result(timeout=5)
            workers.step()

    def test_worker_does_not_follow_an_uncertain_attempt_with_an_inbox_wake(self):
        who = "worker1"
        side = self.add(only=[who], side=True)
        self.judge.return_value = [notice("ACT", f"side {who} {side}", who, side, "side task fits", "", "next")]
        self.post(who)
        since = time.time() - 60
        self.typed.side_effect = None
        self.typed.return_value = session_delivery.UNCERTAIN
        with patch.object(loop.claude, "side_effect", lambda pane, seat: dict(self.idle(pane), since=since)), \
                patch.object(chat_delivery.InboxRound, "delivered_side_offer", return_value=True), \
                loop._service() as channel, closing(DeliveryWorkers()) as workers:
            self.worker_round(channel, workers)
        self.assertEqual([call.args[2] for call in self.typed.call_args_list], [loop.line(loop.NEXT, who)])
        self.assertEqual(self.outcomes(), {})

    def test_busy_member_keeps_unread_dm_until_its_inbox_wake_can_arrive(self):
        who = "worker2"
        self.post(who)
        self.codex.side_effect = lambda cfg, pane: dict(self.idle(pane), state="busy")
        loop.one_round()
        self.send.assert_not_called()
        self.assertEqual(self.outcomes(), {})
        with eng.data() as db:
            convo, = chat.run(db, self.cfg, who, "inbox")["conversations"]
            self.assertEqual(convo["unread"], 1)

        self.codex.side_effect = lambda cfg, pane: self.idle(pane)
        loop.one_round()
        self.assertEqual(self.outcomes(), {who: "sent"})
        self.assertEqual(self.send.call_args.args[:2], (["answer", who, "%8"], self.fixed(who) + "\n"))
        with eng.data() as db:
            conversation, = chat.run(db, self.cfg, who, "inbox")["conversations"]
            self.assertEqual(conversation["unread"], 1)
        loop.one_round()
        self.assertEqual(self.send.call_count, 1)

    def test_only_proven_preinput_failures_allow_retry(self):
        self.post(*self.cfg["members"], "lead")
        self.typed.side_effect = None
        self.typed.return_value = session_delivery.REFUSED
        self.send.return_value = (2, BODY, "", None)
        self.external.return_value = "uncertain"
        loop.one_round()
        self.assertEqual(self.outcomes(), dict(worker1="backoff", worker2="backoff", worker3="uncertain", lead="uncertain"))
        with eng.data() as db:
            wakes = value(db, chat_wake.STATE)
            for entry in wakes.values():
                entry["until"] = 0
            value(db, chat_wake.STATE, wakes)
        self.typed.return_value = "input changed after paste"
        self.send.return_value = (None, "", "", "timed out")
        loop.one_round()
        loop.one_round()
        self.assertEqual(self.outcomes(), dict.fromkeys(["lead", *self.cfg["members"]], "uncertain"))
        self.assertEqual((self.send.call_count, self.typed.call_count, self.external.call_count), (3, 2, 1))
        self.assert_private()

    def assert_private(self):
        for path in Path(self.team).glob("*.log"):
            self.assertNotIn(BODY, path.read_text())
        with eng.data() as db:
            self.assertNotIn(BODY, str(value(db, chat_wake.STATE)))

    def test_sender_failures_do_not_break_the_round_or_retry(self):
        self.post(*self.cfg["members"], "lead")
        self.external.side_effect = subprocess.TimeoutExpired([BODY], 5)
        self.typed.side_effect = RuntimeError(BODY)
        self.send.side_effect = [(5, BODY, "", None), subprocess.TimeoutExpired([BODY], 5)]
        loop.one_round()
        loop.one_round()
        self.assertEqual(self.outcomes(), dict.fromkeys(["lead", *self.cfg["members"]], "uncertain"))
        self.assertEqual((self.send.call_count, self.typed.call_count, self.external.call_count), (2, 1, 1))
        self.assert_private()

    def test_unavailable_chat_does_not_break_round_logging(self):
        with patch.object(chat_wake, "step", side_effect=RuntimeError(BODY)):
            loop.one_round()
        self.assertTrue(Path(self.team, "rounds.log").read_text())
        self.assert_private()

    def test_external_without_sender_never_receives_direct_typing(self):
        member = self.cfg["members"]["worker2"]
        del member["answer_send"], member["send"]
        eng.write(self.cfg)
        self.post("worker2")
        loop.one_round()
        self.assertEqual(self.outcomes(), {"worker2": "backoff"})
        self.send.assert_not_called()
        self.typed.assert_not_called()

    def test_new_pane_or_changed_sender_blocks_the_old_command(self):
        self.post("worker2", "worker3")

        def change(*args):
            self.cfg["members"]["worker2"]["answer_send"] = ["other", "{pane}"]
            eng.write(self.cfg)
            loop.signs.return_value = ({}, {"%8": {"worker2"}, "%7": {"worker3"}})
            return False

        self.lead_step.side_effect = change
        loop.one_round()
        self.assertEqual(self.outcomes(), {"worker2": "backoff", "worker3": "backoff"})
        self.send.assert_not_called()
        self.typed.assert_not_called()

    def test_configured_send_receives_the_resolved_pane(self):
        del self.cfg["members"]["worker2"]["answer_send"]
        eng.write(self.cfg)
        self.post("worker2")
        loop.one_round()
        self.assertEqual(self.send.call_args.args[:2], (["send", "worker2", "%8"], self.fixed("worker2") + "\n"))

    def test_session_change_before_enter_stops_delivery(self):
        self.post("worker1")

        def change(cfg, pane, line, *, before_enter):
            self.server.return_value = ["10", "21"]
            before_enter()

        self.typed.side_effect = change
        loop.one_round()
        self.server.return_value = PIN
        loop.one_round()
        self.typed.assert_called_once()
        self.assertEqual(self.outcomes(), {"worker1": "uncertain"})

    def test_private_round_worker_owns_probe_and_delivery_then_exits(self):
        import threading
        from agents import adapter_protocol

        workers, messages = [], []

        def probe(pane, seat):
            workers.append(threading.current_thread())
            return dict(self.idle(pane), pin=[pane, 1], model="sample", used=17)

        def deliver(*args, **kwargs):
            workers.append(threading.current_thread())
            return self.type_line(*args, **kwargs)

        def status(*args):
            messages.append(original(*args))
            return messages[-1]

        original = adapter_protocol.status
        loop.claude.side_effect = probe
        self.typed.side_effect = deliver
        self.post("worker1")
        with patch.object(adapter_protocol, "status", side_effect=status), patch("socket.socket") as socket:
            loop.one_round()
            socket.assert_not_called()
        self.assertEqual(self.outcomes(), {"worker1": "sent"})
        self.typed.assert_called_once()
        self.assertEqual(len(set(workers)), 1)
        self.assertFalse(workers[0].is_alive())
        self.assertEqual({m["who"] for m in messages}, set(self.cfg["members"]))
        self.assertNotIn(BODY, str(messages))
        saved = eng.status()["states"]["worker1"]
        self.assertEqual((saved["session"], saved["pin"], saved["used"]), ("session1", ["%1", 1], 17))
        loop.one_round()
        self.assertIsNot(workers[-1], workers[0])
        self.assertFalse(workers[-1].is_alive())
        self.typed.assert_called_once()

    def test_lost_or_mismatched_reply_after_enter_never_retries(self):
        from agents import adapter_protocol

        self.post("worker1", "worker2")
        wrong = adapter_protocol.outcome("0" * 32, "worker2", "refused", "")
        with patch.object(adapter_protocol, "outcome", side_effect=[BrokenPipeError(), wrong]):
            loop.one_round()
        loop.one_round()
        self.assertEqual(self.outcomes(), {"worker1": "uncertain", "worker2": "uncertain"})
        self.typed.assert_called_once()
        self.send.assert_called_once()

    def test_private_observation_failure_hides_only_one_member(self):
        from agents import embedded

        original = embedded._observe

        def read(look, who, member, seat):
            if who == "worker1":
                raise BrokenPipeError
            return original(look, who, member, seat)

        self.post("worker1", "worker2")
        with patch.object(embedded, "_observe", side_effect=read):
            loop.one_round()
        self.typed.assert_not_called()
        self.assertEqual(self.outcomes(), {"worker2": "sent"})
        self.assertEqual(eng.status()["states"]["worker1"]["state"], "unreadable")
        loop.one_round()
        self.typed.assert_called_once()

    def test_private_action_is_bound_to_one_claim_and_fixed_inbox(self):
        from agents import embedded
        from domain import remote

        who = "worker1"
        seen = self.idle("%1")
        with embedded.service(loop.look, self.typed, self.send, lambda: str(Path(eng.__file__).resolve()), eng.folder) as channel:
            for line in (BODY, self.fixed("worker2"), str(self.fixed(who))):
                self.assertEqual(channel.inbox(self.cfg, who, seen, line, lambda: True), "blocked")
            with patch.object(channel, "_receive", wraps=channel._receive) as receive:
                channel.inbox(self.cfg, who, seen, self.fixed(who), lambda: True)
                msg, *binding = receive.call_args.args
                self.assertEqual(remote.message(msg, remote.TO_CONNECTOR)[0], "action")
                self.assertNotIn("Run:", str(msg))
                self.assertEqual(receive(msg, *binding)["result"], remote.UNCERTAIN)
                for seq, change in enumerate((dict(action="next"), dict(who="other"), dict(session="other")), 2):
                    self.assertEqual(receive(dict(msg, seq=seq, **change), *binding)["result"], remote.REFUSED)
            self.typed.assert_called_once()
        self.assertEqual(channel.observe(who, {}, None)["state"], "unreadable")

    def test_private_service_unwinds_without_a_listener_or_child(self):
        import threading
        from agents import embedded

        workers = []

        def look(*args):
            workers.append(threading.current_thread())
            return dict(self.idle("%1"), state="unknown", hook_state="busy", quota=45.0)

        with patch("subprocess.Popen") as child, patch("socket.socket") as listener:
            with self.assertRaisesRegex(RuntimeError, "round failed"):
                with embedded.service(look, None, None, None, None) as channel:
                    seen = channel.observe("worker1", {}, None)
                    self.assertEqual((seen["state"], seen["hook_state"], seen["quota"]), ("unknown", "busy", 45.0))
                    raise RuntimeError("round failed")
            child.assert_not_called()
            listener.assert_not_called()
        self.assertFalse(workers[0].is_alive())

    def test_replacement_between_preflight_and_enter_fences_the_old_worker(self):
        self.post("worker1")
        sent = []

        def replace(cfg, pane, line, *, before_enter):
            with eng.data() as db:
                saved = value(db, "embedded")
                value(db, "embedded", dict(saved, generation="replacement"))
            before_enter()
            sent.append(line)

        self.typed.side_effect = replace
        loop.one_round()
        self.typed.assert_called_once()
        self.assertEqual(sent, [])
        self.assertEqual(self.outcomes(), {"worker1": "sending"})
        self.typed.side_effect = self.type_line
        loop.one_round()
        self.assertEqual(self.outcomes(), {"worker1": "sent"})
