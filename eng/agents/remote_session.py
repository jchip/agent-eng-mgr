"""A connector for explicitly registered, already running Claude messaging sessions."""
import fcntl
from functools import partial
import json
import os
from pathlib import Path
import re
import stat
import time
import uuid

from agents import claude_probe as probe, claude_socket, claude_transcript, remote_display, remote_ssh
from agents.adapters import adapter, ProbeIO
from agents.remote_connector import Connector, Stream
from domain import remote
from domain.errors import No
from domain.values import FixedLine, PLAIN

CLAIM = "remote-claim.json"


def private(root):
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise No("expected a private connector directory")


def write(path, payload):
    data = json.dumps(payload)
    if len(data) >= remote.LIMIT:
        raise No("message too long")
    temp = path.with_suffix(".new")
    with open(temp, "w", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW, 0o600)) as file:
        file.write(data)
    os.replace(temp, path)


def ask(folder, who, op, args):
    """One outstanding command per local worker. The caller cannot choose a different identity."""
    private(folder)
    with open(folder / CLAIM) as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise No("another request is in progress")
        claim = json.load(file)
        if who and who != claim["who"]:
            raise No("wrong member for this claim")
        key = uuid.uuid4().hex
        write(folder / "request.json", dict(id=key, token=claim["token"], op=op, args=args))
        end = time.monotonic() + 20
        while time.monotonic() < end:
            time.sleep(.05)
            try:
                reply = json.loads((folder / "answer.json").read_text())
            except FileNotFoundError:
                continue
            if reply["id"] == key:
                if reply["ok"] is None:
                    break
                if not reply["ok"]:
                    raise No(reply["data"]["error"])
                return reply["data"]
    raise No("result unknown. Check next or chat before repeating")


class Session:
    actions = ("next", "inbox")

    def __init__(self, folder, who, pid, session):
        self.folder, self.who = folder, who
        self.pid, self.session, self.birth = pid, session, probe.process_started(pid)
        self.pending = self.last = None
        self.bound = None
        self.adapter = adapter("claude")
        self.lines = {name: FixedLine(name, who, folder=str(folder), program=str(Path(__file__).resolve().parents[1] / "eng.py"))
                      for name in self.actions}

    def _registration(self):
        seat = lambda pid: (self.who if pid == self.pid else None, 0)
        found = probe.registration(probe.sessions, self.who, seat)
        if (not self.birth or probe.process_started(self.pid) != self.birth or not found
                or found.get("sessionId") != self.session or found.get("pid") != self.pid
                or found.get("_continuation") or found.get("kind") == "bg"
                or found.get("peerProtocol") != claude_socket.PROTOCOL or not found.get("messagingSocketPath")):
            raise No("bound session unavailable")
        identity = (found.get("procStart"), found["messagingSocketPath"])
        if self.bound and self.bound != identity:
            raise No("bound session changed")
        self.bound = identity
        return found

    def look(self):
        current = self._registration()
        session = partial(probe.claude, lambda seat: [(self.who, 0, current)],
                          partial(probe.model_process, probe.process_started),
                          partial(claude_transcript.last_step, claude_transcript._is_compact_user, lambda: (900, 30)))
        seen = self.adapter.observe(ProbeIO(None, session), {}, self.who, None)
        if seen.get("session") != self.session or seen.get("_continuation"):
            raise No("bound session changed")
        state = seen["state"] if seen["state"] in remote.STATES else "unreadable"
        result = dict(state=state, session=json.dumps([self.pid, self.birth, self.session, current.get("procStart")]))
        if type(seen.get("used")) is int and 0 < seen["used"] < 2**63:
            result["used"] = seen["used"]
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,255}", seen.get("model") or ""):
            result["model"] = seen["model"]
        if seen.get("effort"):
            result["effort"] = seen["effort"]
        return result

    def act(self, action, args):
        if action not in self.actions or args:
            return "unsupported action"
        current = self._registration()

        def guard():
            if current != self._registration() or self.look()["state"] != "idle":
                raise No("session changed before delivery")

        try:
            result = self.adapter.message(current, self.lines[action], guard, "remote")
        except No:
            return "session changed before delivery"
        if result == "":
            return True
        return None if result == claude_socket.UNCERTAIN else result or "no messaging endpoint"

    def poll(self, connector):
        if self.pending or connector._of(self.who)["open"]:
            return
        try:
            request = json.loads((self.folder / "request.json").read_text())
        except FileNotFoundError:
            return
        remote.fields(request, {"id": str, "token": str, "op": str, "args": dict}, "worker request")
        if request["id"] == self.last or connector.workers.get(request["token"]) != self.who:
            return
        self.pending = self.last = request["id"]
        try:
            self._registration()
            connector.ask(request["token"], request["op"], request["args"])
        except No:
            self.reply(False, "invalid request or session")

    def reply(self, ok, text):
        if self.pending:
            try:
                data = json.loads(text) if ok else dict(error=text)
            except ValueError:
                data = dict(message=text)
            write(self.folder / "answer.json", dict(id=self.pending, ok=ok, data=data))
            self.pending = None


def bound(root):
    """{member: its driver} of the prestarted sessions that members.json names."""
    private(root)
    members = json.loads((root / "members.json").read_text())
    drivers, pids = {}, set()
    if not isinstance(members, dict) or not members:
        raise No("expected prestarted members")
    for who, item in members.items():
        remote.fields(item, {"pid": int, "session": str}, who)
        if not PLAIN.fullmatch(who) or not 0 < item["pid"] < 2**31 or item["pid"] in pids:
            raise No("expected distinct prestarted members")
        pids.add(item["pid"])
        folder = root / who
        folder.mkdir(mode=0o700, exist_ok=True)
        private(folder)
        drivers[who] = Session(folder, who, **item)
        drivers[who]._registration()
    return drivers


def talk(connector, stream, welcomed=lambda: None, deadline=lambda: None):
    """One connection until its end."""
    if connector.dashboard:
        connector.dashboard.state = "connecting"
    try:
        _talk(connector, stream, welcomed, deadline)
    finally:
        if connector.dashboard:
            connector.send = None
            connector.dashboard.state = "disconnected"
            connector.publish()


def _talk(connector, stream, welcomed, deadline):
    connector.connect(stream.send)
    while (messages := stream.read(.1)) is not None:
        for message in messages:
            connector.receive(message)
            if message["type"] == "welcome":
                welcomed()
                for token, who in connector.workers.items():
                    write(connector.drivers[who].folder / CLAIM, dict(who=who, token=token))
        deadline()
        connector.beat()
        for driver in connector.drivers.values():
            driver.poll(connector)


def connect():
    """The child gets only its own HOME and the two pipes. It has no team directory."""
    root = Path.home()
    connector = Connector(root / "journal.json", bound(root))
    try:
        talk(connector, Stream(0, 1))
    finally:
        connector.close()


def dial(root):
    """Connect the sessions of this user to a central team on another machine. One process and one journal for all connections."""
    root = Path(root).resolve()
    private(root)
    cfg = remote_ssh.settings(root)
    dashboard = remote_display.Snapshot(cfg, partial(write, root / remote_display.FILE), remote_display.read(root))
    connector = Connector(root / "journal.json", bound(root), f"{cfg['team']}/{cfg['connector']}", dashboard=dashboard)
    try:
        connector.beat()
        remote_ssh.dial(cfg, partial(talk, connector), partial(_wait, connector))
    except KeyboardInterrupt:
        raise SystemExit(130)
    finally:
        dashboard.state = "stopped"
        connector.publish()
        connector.close()


def _wait(connector, delay):
    """During reconnect backoff, refresh local readings without a wire."""
    end = time.monotonic() + delay
    while (left := end - time.monotonic()) > 0:
        connector.beat()
        time.sleep(min(left, 2))
