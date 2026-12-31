"""Foreground pipe transport and the small set of member commands available at a connector."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys

from agents import remote_session
from agents.remote_connector import Stream
from domain.errors import No
from domain.remote import LIMIT
from domain.team import lead_only
from engine import remote_hub, remote_members
from .chat import read_body


def serve(handoff, reports, who, name, settings):
    cfg = handoff.team()
    lead_only(cfg, who, "connect members")
    bindings = cfg.get("remotes", {})
    if name not in bindings:
        raise No("unknown connector")
    home = Path(settings).resolve()
    remote_session.private(home)
    if home == Path(handoff.folder()).resolve():
        raise No("use a separate connector directory")

    @contextmanager
    def checked():
        with handoff.data() as db:
            current = handoff.team()
            if current.get("remotes") != bindings:
                raise No("remote binding changed")
            remote_members.cancel_withdrawn(db, current)
            yield db

    program = str(Path(handoff.program).resolve())
    with subprocess.Popen([sys.executable, "-E", "-s", program, "_remote_connector"], cwd=home,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={"HOME": str(home), "PATH": os.defpath}) as child:
        stream = Stream(child.stdout.fileno(), child.stdin.fileno())
        ops = remote_members.operations(bindings, handoff, reports)
        link = remote_hub.Link(name, bindings, checked, ops, stream.send)
        try:
            while (messages := stream.read(.1)) is not None:
                for message in messages:
                    if message.get("type") == "hello" and set(message["members"]) != set(bindings[name]["members"]):
                        raise No("the connector must bind exactly the configured members")
                    link.receive(message)
                link.poll()
        except KeyboardInterrupt:
            raise SystemExit(130)
        finally:
            child.stdin.close()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)
            link.data = handoff.data
            link.close()
        if child.returncode:
            raise No("connector exited")


def _request(cmd, a):
    if cmd == "next":
        return cmd, {} if a["task"] is None else {"task": a["task"]}
    if cmd == "report":
        args = dict(a)
        path = args.pop("file")
        if path:
            with open(path, encoding="utf-8") as file:
                args["text"] = file.read(LIMIT)
            if not args["text"].strip() or len(args["text"]) >= LIMIT:
                raise No("expected a small text report")
        return cmd, args
    op = a.get("chat_cmd")
    if cmd == "inbox" or (cmd == "chat" and op == "inbox"):
        return "inbox", {}
    if cmd == "chat" and op in ("read", "send", "ack"):
        args = dict(chat=a["ref"])
        if any(a.get(k) is not None for k in ("before", "limit", "task", "request_id")):
            raise No("unsupported remote chat option")
        if op == "send":
            args["body"] = read_body(a["text"], a["stdin"])
        elif op == "ack":
            args["through"] = a["through"]
        elif a.get("after") is not None:
            args["after"] = a["after"]
        return "chat-" + op, args
    raise No("unsupported remote member operation")


def worker(folder, who, cmd, a):
    op, args = _request(cmd, a)
    return json.dumps(remote_session.ask(Path(folder), who, op, args), indent=2)
