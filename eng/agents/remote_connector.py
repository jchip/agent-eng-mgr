"""The side of the second machine. It owns its assistants, shells, terminal and hooks, and never sees the team's files.

A driver is one prestarted, explicitly bound assistant:
    actions            the fixed actions it can take
    look()             {state, session, used?, quota?, model?}. The session may be any local text
    act(action, args)  True: the assistant has it. A text: surely nothing was typed, and why. None or an error: unclear
    reply(ok, text)    the answer to a request of this assistant. ok is None if nobody knows whether it was done"""
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import select
import time
import uuid

from agents import adapter_protocol, remote_transport
from domain import remote
from domain.errors import No, ValidationError

OBSERVE = 1         # seconds between background session probes
BEAT = 5            # seconds between two status messages without a change
KEEP = 20           # remembered actions per member. Central has one open at a time


def _private(path, flags):
    return os.open(path, flags, 0o600)


def _mark(file):
    info = os.stat(file)
    return info.st_dev, info.st_ino


class Stream:
    """JSON lines over two file descriptors, as a pipe or an ssh process gives them."""

    def __init__(self, source, sink):
        self.source, self.sink, self.rest = source, sink, b""

    def send(self, message):
        data = json.dumps(message).encode() + b"\n"
        if len(data) > remote.LIMIT:
            raise ValidationError("the message is too long")
        while data:
            try:
                data = data[os.write(self.sink, data):]
            except BlockingIOError:
                if not remote_transport.current.get():
                    raise
                remote_transport.check()
                select.select([], [self.sink], [], .1)

    def read(self, wait):
        """The messages that are there. None at the end of the connection."""
        if not select.select([self.source], [], [], wait)[0]:
            return []
        data = os.read(self.source, 65536)
        if not data:
            return None
        *lines, self.rest = (self.rest + data).split(b"\n")
        if len(self.rest) > remote.LIMIT:
            raise ValidationError("the message is too long")
        return [json.loads(line) for line in lines]


class Connector:
    """One process, one journal, one thread. The lock is held until the process ends, and each write checks that it still counts."""

    def __init__(self, journal, drivers, to=None, dashboard=None):
        self.file, self.run, self.dial, self.mark = Path(journal), uuid.uuid4().hex, 0, None
        self.lock = open(self.file.with_suffix(".lock"), "a", opener=_private)
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock.close()
            raise No("another connector uses this journal") from None
        try:
            self.journal = self._load_journal()
            # Binding a terminal can write its local team files. Only the holder may bind.
            self.drivers = drivers() if callable(drivers) else drivers
            self.journal["boot"] += 1
            self._save()
        except BaseException:
            self.close()
            raise
        self.workers = {secrets.token_hex(16): who for who in self.drivers}      # each assistant gets only its own
        self.shown, self.send = {}, None
        self.observe_at = {}
        self.to = {"to": to} if to else {}        # the team that this journal is for. Another one refuses it
        self.dashboard = dashboard

    def _load_journal(self):
        try:
            journal = json.loads(self.file.read_text())
            self.mark = _mark(self.file)
            return journal
        except FileNotFoundError:
            return dict(id=uuid.uuid4().hex, boot=0, members={})
        except ValueError:
            raise No(f"cannot read the journal {self.file}") from None

    def close(self):
        self.lock.close()

    def _own(self):
        try:
            mine = _mark(self.lock.fileno()) == _mark(self.file.with_suffix(".lock")) and (not self.mark or self.mark == _mark(self.file))
        except (OSError, ValueError):
            mine = False
        if not mine:
            raise No("the journal was moved, replaced or closed. Stop this connector")

    def _save(self):
        """On disk before anything is done or answered, also after a power loss."""
        self._own()
        new = self.file.with_suffix(".new")
        with open(new, "w", opener=_private) as f:
            json.dump(self.journal, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(new, self.file)
        self.mark = _mark(self.file)
        folder = os.open(self.file.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)

    def _of(self, who):
        """last: the newest action number. actions: its latest results. n, open: the newest request number and those without an answer."""
        return self.journal["members"].setdefault(who, dict(last=0, actions={}, n=0, open=[]))

    def _look(self, who):
        """The local session never leaves, only a mark that tells two of them apart."""
        remote_transport.check()
        try:
            seen = dict(self.drivers[who].look())
        except (No, OSError, ValueError):
            seen = dict(state="unreadable", session="")
        if self.dashboard:
            self.dashboard.observe(who, self.drivers[who], seen)
        mark = sha256(f"{self.journal['id']} {who} {seen['session']}".encode()).hexdigest()[:32]
        return adapter_protocol.status(who, seen, mark)

    def connect(self, send):
        """Say hello on a new connection and ask again for what got no answer."""
        self.send, self.shown, self.dial = send, {}, self.dial + 1
        members = {who: dict(session=self._look(who)["session"], actions=list(d.actions), last=self._of(who)["last"], **self._agent(d))
                   for who, d in self.drivers.items()}
        send(dict(type="hello", version=remote.VERSION, journal=self.journal["id"], run=self.run, boot=self.journal["boot"],
                  dial=self.dial, members=members, **self.to))
        self.beat()
        for who in self.drivers:
            for request in self._of(who)["open"]:
                send(request)

    def _agent(self, driver):
        """Claude Code is the default of this field, so an older team understands the hello of its members."""
        name = driver.adapter.profile.name if hasattr(driver, "adapter") else "claude"
        return {} if name == "claude" else {"agent": name}

    def beat(self, now=None, *, background=False):
        now = time.monotonic() if now is None else now
        for who in self.drivers:
            last, at = self.shown.get(who, (None, 0))
            heartbeat = now - at >= BEAT
            if background and not heartbeat and now < self.observe_at.get(who, 0):
                continue
            seen = self._look(who)
            self.observe_at[who] = now + OBSERVE
            if self.send and (seen != last or heartbeat):
                self.send(seen)
                self.shown[who] = seen, now
        self.publish()

    def publish(self, delivering=None):
        if self.dashboard:
            self.dashboard.publish(self.journal["members"], delivering)

    def receive(self, raw):
        kind, body = remote.message(raw, remote.TO_CONNECTOR)
        if self.dashboard:
            self.dashboard.contact = time.time()
            if kind == "welcome":
                self.dashboard.state = "connected"
        if kind == "refuse":
            raise No(body["reason"])
        if kind == "reply":
            for who, driver in self.drivers.items():
                if any(request["id"] == body["id"] for request in self._of(who)["open"]):
                    driver.reply(None if body.get("unknown") else body["ok"], body["text"])
                    self._of(who)["open"] = [request for request in self._of(who)["open"] if request["id"] != body["id"]]
                    self._save()
        if kind in ("query", "action"):
            result, reason = self._known(**body) if kind == "query" else self._act(**body)
            self.send(adapter_protocol.outcome(body["id"], body["who"], result, reason))

    def _known(self, id, who, seq):
        """The saved result. A number that was never here is used up first, so the action can't be typed when it arrives later."""
        mine = self._of(who)
        if id in mine["actions"]:
            return mine["actions"][id]
        if seq <= mine["last"]:
            return remote.UNCERTAIN, "too old for the journal"
        return self._note(who, id, seq, remote.UNKNOWN, "")

    def _act(self, id, who, seq, session, action, args):
        """At most once: the journal says uncertain before the driver may type. Only a higher number than all before is new."""
        mine = self._of(who)
        if id in mine["actions"] or seq <= mine["last"]:
            return self._known(id, who, seq)
        driver = self.drivers.get(who)
        if not driver:
            return self._note(who, id, seq, remote.REFUSED, "no such member here")
        self.observe_at.pop(who, None)       # refresh this member again after the action
        seen = self._look(who)
        why = ("it can't take this action" if action not in driver.actions else "the session changed" if seen["session"] != session
               else f"it is {seen['state']}" if seen["state"] != "idle" else None)
        if why:
            return self._note(who, id, seq, remote.REFUSED, why)
        self._note(who, id, seq, remote.UNCERTAIN, "the connector stopped during the delivery", delivering=who)
        return self._note(who, id, seq, *adapter_protocol.perform(driver.act, action, args))

    def _note(self, who, id, seq, result, reason, *, delivering=None):
        mine = self._of(who)
        mine["last"] = max(mine["last"], seq)
        mine["actions"] = dict(list({**mine["actions"], id: [result, reason]}.items())[-KEEP:])
        self._save()
        self.publish(delivering)
        return result, reason

    def ask(self, token, op, args):
        """A request of one assistant. Its token decides who asks, so it can't speak for another member."""
        who = self.workers.get(token)
        if not who:
            raise No("unknown worker")
        mine = self._of(who)
        request = dict(type="request", id=uuid.uuid4().hex, who=who, n=mine["n"] + 1, op=op, args=args)
        remote.message(request, remote.TO_CENTRAL)
        if len(json.dumps(request)) >= remote.LIMIT:
            raise ValidationError("the request is too long")
        mine["n"] += 1
        mine["open"].append(request)
        self._save()
        try:
            if self.send:
                self.send(request)
        except OSError:
            pass            # the connection ended. The next one sends it
        return request["id"]
