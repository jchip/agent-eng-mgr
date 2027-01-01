"""Engine-scoped adapter service. Only this process holds its work queue and reply futures."""
from concurrent.futures import CancelledError, Future
from queue import SimpleQueue
from threading import Event, Lock, Thread, current_thread
from contextlib import contextmanager
import json
import uuid

from agents import adapter_protocol, session_delivery
from agents.adapters import adapter
from agents.member_lifecycle import Lifecycle
from domain import remote
from domain.assistants import member as assistant
from domain.values import FixedLine


local_lifecycle = Lifecycle()


def _identity(seen):
    # Local pins can be structured. Keep the original values for native rechecks.
    return json.dumps([seen.get("session"), seen.get("pin")], sort_keys=True)


def _observe(look, who, member, seat):
    seen = look(member, seat)
    if not seen:
        return None, seen
    fields = dict(state=seen["state"] if seen.get("state") in remote.STATES else "unreadable")
    for key, kind in (("used", int), ("model", str), ("quota", float)):
        if type(seen.get(key)) is kind:
            fields[key] = seen[key]
    detail = {k: v for k, v in seen.items() if k not in fields}
    if fields["state"] != seen["state"]:
        detail["state"] = seen["state"]
    return adapter_protocol.status(who, fields, _identity(seen)), detail


@contextmanager
def service(look, deliver_line, invoke_send, program, folder, *, identity=None, generation=None, probes=None, reporting=None):
    channel = Channel(look, deliver_line, invoke_send, program, folder, identity, generation, probes, reporting)
    worker = channel.worker = Thread(target=channel.run, name="embedded-adapter", daemon=True)
    worker.start()
    try:
        yield channel
    finally:
        channel.close()
        worker.join(1 if channel.observation and not channel.observation.done() else None)


class Channel:
    lifecycle = local_lifecycle

    def __init__(self, look, deliver_line, invoke_send, program, folder, identity, generation, probes, reporting):
        self.identity, self.generation, self._reporting = identity, generation, reporting
        self._look, self._probes = look, probes or {}
        self._deliver, self._send = deliver_line, invoke_send
        self._program, self._folder = program, folder
        self._seq, self._last = 0, {}
        self._sequence = Lock()
        self._queue = SimpleQueue()
        self.closed = Event()
        self.observation = None

    def run(self):
        queue = self._queue
        while (item := queue.get()) is not None:
            name, args, reply = item
            try:
                result = self._perform(name, args)
            except BaseException as error:
                reply.set_exception(error)
            else:
                reply.set_result(result)

    def _perform(self, name, args):
        if name == "round":
            observe, pulse = args

            def completed():
                if self.closed.is_set():
                    raise CancelledError
                if pulse:
                    pulse()

            with self._reporting(completed, cancel=self.closed):
                completed()
                return observe()
        if name == "observe":
            return _observe(self._look, *args)
        if name == "action":
            return self._receive(*args)
        return self._probes[name](*args)

    def close(self):
        self.closed.set()
        self._queue.put(None)

    def submit_observation(self, observe, pulse):
        if self.observation and not self.observation.done():
            raise RuntimeError("round observation already in flight")
        self.observation = Future()
        self._queue.put(("round", (observe, pulse), self.observation))
        return self.observation

    def _submit(self, name, args):
        reply = Future()
        self._queue.put((name, args, reply))
        return reply

    def _call(self, name, *args):
        if self.closed.is_set():
            raise BrokenPipeError
        if current_thread() is self.worker:
            return self._perform(name, args)
        return self._submit(name, args).result()

    def probe(self, name):
        if name not in self._probes:
            raise ValueError("unknown probe")
        return lambda *args: self._call(name, *args)

    def observe(self, who, member, seat):
        if "remote" in member:
            return dict(member["remote"])
        try:
            message, detail = self._call("observe", who, member, seat)
            if message is None and not detail:
                return detail
            kind, body = remote.message(message, remote.TO_CENTRAL)
            if kind == "status" and body["who"] == who and body["session"] == _identity(detail):
                # Restore local-only pins and native states outside the wire vocabulary.
                return {**{k: v for k, v in body.items() if k not in ("who", "session")}, **detail}
        except Exception:
            pass
        return dict(state="unreadable", since=None, used=0)

    def inbox(self, cfg, who, seen, line, ready, action_id=None, *, queued=True):
        if type(line) is not FixedLine or line != FixedLine("inbox", who, program=self._program(), folder=self._folder()):
            return "blocked"
        action, args = remote.action_of(line, who)
        with self._sequence:
            self._seq += 1
            seq = self._seq
        request = dict(type="action", id=action_id or uuid.uuid4().hex, who=who, seq=seq,
                       session=_identity(seen), action=action, args=args)
        if self.closed.is_set():
            return "blocked"
        reply = (self._call("action", request, cfg, who, seen, ready) if queued
                 else self._receive(request, cfg, who, seen, ready))
        kind, body = remote.message(reply, remote.TO_CENTRAL)
        if kind != "outcome" or body["who"] != who or body["id"] != request["id"]:
            return "uncertain"
        return {remote.DELIVERED: "sent", remote.REFUSED: "blocked"}.get(body["result"], "uncertain")

    def _receive(self, request, cfg, who, seen, ready):
        kind, body = remote.message(request, remote.TO_CONNECTOR)
        member = cfg["members"][who]

        def act(action, args):
            if (action != "inbox" or args or body["who"] != who or "remote" in member
                    or body["session"] != _identity(seen)):
                return "target changed"
            try:
                if not ready():
                    return "target changed"
            except Exception:
                return "preflight failed"
            def authorize():
                return ready(arm=True) if self.generation else ready()

            line = FixedLine(action, who, program=self._program(), folder=self._folder())
            command = member.get("answer_send") or member.get("send")
            if command:
                if not authorize():
                    return "target changed"
                ok, _ = self._send(command, line, retry_busy=True)
                if ok is None:
                    sender = adapter(member.get("agent")).lead_sender
                    if sender and sender.failure(2, action, seen.get("context_left")) == "blocked":
                        return "blocked"
                return True if ok is True else None
            if assistant(member).external or member.get("state"):
                return "no sender"

            return session_delivery.inbox(self._deliver, cfg, member["pane"], seen, line, authorize, member.get("agent"))

        if kind != "action":
            raise ValueError("expected an action")
        with self._sequence:
            if body["seq"] <= self._last.get(who, 0):
                return adapter_protocol.outcome(body["id"], who, remote.UNCERTAIN, "duplicate")
            self._last[who] = body["seq"]
        return adapter_protocol.outcome(body["id"], who, *adapter_protocol.perform(act, body["action"], body["args"]))
