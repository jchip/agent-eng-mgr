"""Pipe and ssh transports and the small set of member commands available at a connector."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from agents import remote_session
from agents.remote_connector import Stream
from domain.errors import No
from domain.remote import LIMIT
from domain.team import lead_only
from engine import remote_hub, remote_members
from store.db import DatabaseError
from .chat import read_body

QUIET = 60          # a connector sends its status every 5 seconds. Without one the other end is gone


class Changed(No):
    """The owner changed the settings. A new connection starts with the new ones."""


def _link(handoff, reports, name, send, *, labelled=False):
    """Check just this connector's binding and generation in each transaction."""
    with handoff.data() as db:
        cfg = handoff.team()
        bindings = cfg.get("remotes", {})
        if name not in bindings:
            raise No("unknown connector")
        scope = remote_hub.scope(cfg, name)
        epoch = remote_hub.load(db)["epochs"].get(name, 0)

    @contextmanager
    def checked():
        with handoff.data() as db:
            current = handoff.team()
            if remote_hub.scope(current, name) != scope or remote_hub.load(db)["epochs"].get(name, 0) != epoch:
                raise Changed(remote_hub.BINDING_CHANGED)
            remote_members.cancel_withdrawn(db, current, name)
            yield db

    label = f"{scope[0]}/{name}" if labelled else None
    link = remote_hub.Link(name, bindings, checked, remote_members.operations(bindings, handoff, reports), send, label=label)
    link.unchecked = handoff.data       # the end of a connection counts also after a change
    return link


def _send_action(stream, message):
    """Fail a stalled transport without holding the shared team lock while it drains."""
    blocking = os.get_blocking(stream.sink)
    try:
        os.set_blocking(stream.sink, False)
        stream.send(message)
    finally:
        os.set_blocking(stream.sink, blocking)


def _run(link, stream, quiet=None):
    """Until the connection ends, or no message came for so many seconds."""
    heard = time.monotonic()
    link.send_action = lambda message: _send_action(stream, message)
    try:
        while (messages := stream.read(.1)) is not None:
            for message in messages:
                heard = time.monotonic()
                if (isinstance(message, dict) and message.get("type") == "hello" and isinstance(message.get("members"), dict)
                        and set(message["members"]) != set(link.bindings[link.connector]["members"])):
                    raise No("the connector must bind exactly the configured members")
                link.receive(message)
            link.poll()
            if quiet and time.monotonic() - heard > quiet:
                break
    finally:
        link.data = link.unchecked
        link.close()


def serve(handoff, reports, who, name, settings):
    lead_only(handoff.team(), who, "connect members")
    home = Path(settings).resolve()
    remote_session.private(home)
    if home == Path(handoff.folder()).resolve():
        raise No("use a separate connector directory")
    link = _link(handoff, reports, name, None)
    program = str(Path(handoff.program).resolve())
    with subprocess.Popen([sys.executable, "-E", "-s", program, "_remote_connector"], cwd=home,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={"HOME": str(home), "PATH": os.defpath}) as child:
        stream = Stream(child.stdout.fileno(), child.stdin.fileno())
        link.send = stream.send
        try:
            _run(link, stream)
        except KeyboardInterrupt:
            raise SystemExit(130)
        finally:
            child.stdin.close()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)
        if child.returncode:
            raise No("connector exited")


def answer(handoff, reports, log, name):
    """Serve one connection on stdin and stdout, as the fixed command of an ssh key. The key's line names team and connector.
    A refusal tells the connector to stop. After anything else it may connect again. Details stay in the central loop.log."""
    stream = Stream(0, os.dup(1))
    nowhere = os.open(os.devnull, os.O_WRONLY)
    for fd in (1, 2):
        os.dup2(nowhere, fd)        # stray output would break the messages or carry central paths to the other machine
    try:
        if os.environ.get("SSH_ORIGINAL_COMMAND"):
            raise No("this key takes no command")
        link = _link(handoff, reports, name, stream.send, labelled=True)
        _run(link, stream, QUIET)
    except Changed:
        pass
    except No as error:
        log(time.time(), f"REMOTE {name} refused: {error}")
        try:
            stream.send(dict(type="refuse", reason=str(error)))
        except OSError:
            pass
    except (OSError, ValueError, DatabaseError) as error:
        log(time.time(), f"REMOTE {name} ended: {type(error).__name__}")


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
