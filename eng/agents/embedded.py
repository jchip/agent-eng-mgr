"""Engine-scoped adapter service. Only this process holds its work queue and reply futures."""
from concurrent.futures import Future
from queue import SimpleQueue
from threading import Thread
from contextlib import contextmanager
import json
import uuid

from agents import adapter_protocol, session_delivery
from agents.adapters import adapter
from domain import remote
from domain.assistants import member as assistant
from domain.values import FixedLine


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
def service(look, deliver_line, invoke_send, program, folder, *, identity=None, generation=None, probes=None):
    channel = Channel(look, deliver_line, invoke_send, program, folder, identity, generation, probes)
    worker = Thread(target=channel.run, name="embedded-adapter")
    worker.start()
    try:
        yield channel
    finally:
        channel.close()
        worker.join()


class Channel:
    def __init__(self, look, deliver_line, invoke_send, program, folder, identity, generation, probes):
        self.identity, self.generation = identity, generation
        self._look, self._probes = look, probes or {}
        self._deliver, self._send = deliver_line, invoke_send
        self._program, self._folder = program, folder
        self._seq = self._last = 0
        self._queue = SimpleQueue()
        self._closed = False

    def run(self):
        queue = self._queue
        while (item := queue.get()) is not None:
            name, args, reply = item
            try:
                if name == "observe":
                    result = _observe(self._look, *args)
                elif name == "action":
                    result = self._receive(*args)
                else:
                    result = self._probes[name](*args)
            except BaseException as error:
                reply.set_exception(error)
            else:
                reply.set_result(result)

    def close(self):
        self._closed = True
        self._queue.put(None)

    def _call(self, name, *args):
        if self._closed:
            raise BrokenPipeError
        reply = Future()
        self._queue.put((name, args, reply))
        return reply.result()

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

    def inbox(self, cfg, who, seen, line, ready, action_id=None):
        if type(line) is not FixedLine or line != FixedLine("inbox", who, program=self._program(), folder=self._folder()):
            return "blocked"
        action, args = remote.action_of(line, who)
        self._seq += 1
        request = dict(type="action", id=action_id or uuid.uuid4().hex, who=who, seq=self._seq,
                       session=_identity(seen), action=action, args=args)
        reply = self._call("action", request, cfg, who, seen, ready)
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
        if body["seq"] <= self._last:
            return adapter_protocol.outcome(body["id"], who, remote.UNCERTAIN, "duplicate")
        self._last = body["seq"]
        return adapter_protocol.outcome(body["id"], who, *adapter_protocol.perform(act, body["action"], body["args"]))
