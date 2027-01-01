"""Pipe and ssh transports and the small set of member commands available at a connector."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

from agents import remote_session
from agents.remote_connector import Stream
from agents.remote_pane import PaneSession
from agents.terminal import backend
from domain.assistants import PROFILES
from domain.config import ConfigValidator
from domain.errors import No
from domain.remote import LIMIT
from domain.team import lead_only
from engine import remote_hub, remote_members
from store.db import DatabaseError, transaction
from store.state import SERVER_PIN, value
from .chat import _INBOX_GUIDE, _PEER_NOTICE, read_body

LOCAL = "remote-local.json"         # marks the team folder of one session, made by its connector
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
    link.agents = scope[2]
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


def _same_members(told, agents):
    if told.keys() != agents.keys():
        raise No("the connector must bind exactly the configured members")
    for who, item in told.items():
        if isinstance(item, dict) and item.get("agent", "claude") != agents[who]:
            raise No(f"{who} runs another assistant than its team expects")


def _run(link, stream, quiet=None):
    """Until the connection ends, or no message came for so many seconds."""
    heard = time.monotonic()
    link.send_action = lambda message: _send_action(stream, message)
    try:
        while (messages := stream.read(.1)) is not None:
            for message in messages:
                heard = time.monotonic()
                if isinstance(message, dict) and message.get("type") == "hello" and isinstance(message.get("members"), dict):
                    _same_members(message["members"], link.agents)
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
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={"HOME": str(home), "PATH": os.environ.get("PATH", os.defpath)}) as child:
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


def _own_team(root, folder, who, agent, pane, terminal):
    """The local team folder of one session in a terminal. Only the guarded senders and readers of this machine use it."""
    mark, team = folder / LOCAL, folder / "team.json"
    mine = dict(connector=str(root), member=who)
    if mark.exists():
        if json.loads(mark.read_text()) != mine:
            raise No(f"{who}: this folder belongs to another connector or member")
    elif team.exists() or (folder / "eng.db").exists():
        raise No(f"{who}: this folder belongs to another team")
    send = ["guarded"]          # never run. It says that the sender may type to this member
    cfg = dict(meta=dict(project="connector", lead=["connector"], terminal=terminal), levels=["any"],
               kinds=dict(look=dict(level="any", helper="connector")),
               members={who: dict(name=who, group="sessions", levels=["any"], agent=agent, pane=pane, send=send, answer_send=send)})
    if wrong := ConfigValidator.validate(cfg):
        raise No(f"{who}: {wrong[0]}")
    if terminal.get("adapter") == "tmux" and not os.path.isabs(terminal.get("socket", "")):
        raise No(f"{who}: terminal needs the absolute socket path")
    if not (server := backend(cfg).server()):
        raise No(f"{who}: its terminal server is not available")
    remote_session.write(mark, mine)
    remote_session.write(team, cfg)
    (folder / "status").mkdir(mode=0o700, exist_ok=True)
    with transaction(str(folder), None, 5) as db:
        value(db, SERVER_PIN, server)
    return cfg


def _pane_session(root, folder, who, agent, pid, session, pane, terminal):
    if agent not in PROFILES:
        raise No(f"{who}: unknown assistant")
    return PaneSession(folder, who, agent, pid, session, pane, _own_team(root, folder, who, agent, pane, terminal))


def connect():
    remote_session.connect(_pane_session)


def register(settings):
    return remote_session.register(settings)


def dial(settings, launch=False, watch=None):
    prepare = None
    if launch:
        from agents.remote_launch import prepare
    try:
        interactive = watch and sys.stdin.isatty() and sys.stdout.isatty()
        remote_session.dial(settings, _pane_session, prepare, watch if interactive else None)
    except KeyboardInterrupt:        # also during the initial checks and binding
        raise SystemExit(130)
    except (No, OSError, ValueError) as error:
        from views.cells import clean
        raise No(clean(str(error)[:500]) or "the connector stopped") from None


def _rpc(config, access):
    from agents.gateway_rpc import serve        # itself says what to install when grpcio is missing
    return serve(config, access)


def gateway(settings):
    from agents import gateway_admin
    try:
        gateway_admin.run(settings, rpc=_rpc)
    except KeyboardInterrupt:
        raise SystemExit(130)


def local(folder):
    """Whether commands in this folder go to a connector. A real team keeps its own commands, whatever lies in its folder."""
    there = lambda name: os.path.isfile(os.path.join(folder, name))
    return there(remote_session.CLAIM) and (there(LOCAL) or not there("team.json"))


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


def _wake_guide(folder, who):
    """The local wake's chat rules with this session's own commands. Nothing of a message goes into them."""
    same = f"--dir {shlex.quote(folder)}" + (f" --from {shlex.quote(who)}" if who else "")
    return [_PEER_NOTICE, "Handle the unread team chat now, in this turn. ID is a conversation's id below.",
            f"Read: aem chat read ID {same}. If it shows fewer messages than unread, start with --after 0 and "
            "continue with --after the last message ID shown, so that none is missed.",
            f"Reply: aem chat send ID --stdin {same}", f"Ack after handling: aem chat ack ID --through MESSAGE_ID {same}",
            *_INBOX_GUIDE[1:]]


def worker(folder, who, cmd, a):
    op, args = _request(cmd, a)
    data = remote_session.ask(Path(folder), who, op, args)
    if cmd == "inbox" and not a.get("json") and any(c.get("unread") for c in data.get("conversations", [])):
        data = {**data, "instructions": _wake_guide(folder, who)}
    return json.dumps(data, indent=2)
