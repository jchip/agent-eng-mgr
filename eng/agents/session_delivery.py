"""Deliver a fixed line through a session's own message channel, else by guarded typing."""
from dataclasses import dataclass
import subprocess
from typing import Callable

from agents.adapters import adapter
from domain.errors import No
from domain.values import FixedLine

CHANGED = "the session changed before the message was sent"
REFUSED = "the session did not take the message"
UNCERTAIN = "the message may have arrived, but the session did not confirm it"
UNSENT = (CHANGED, REFUSED, "invalid pane", "no input line is to be seen", "a text stands in its input line")
IDENTITY = ("pid", "procStart", "sessionId", "name", "status", "statusUpdatedAt", "messagingSocketPath", "peerProtocol", "_continuation")


class Changed(Exception):
    pass


@dataclass(frozen=True)
class SessionIO:
    team: Callable
    server: Callable
    seats: Callable
    registration: Callable
    started: Callable
    composer: Callable
    type_line: Callable


def _channel(agent, line):
    """The assistant's message sender. Slash commands always go through the composer."""
    try:
        send = adapter(agent).message
    except No:
        return None
    return send if type(line) is FixedLine and line.startswith("Run: ") else None


def _target(io, cfg, pane):
    """The registration in this pane, and all that must stay the same until the message is sent."""
    try:
        server, found = io.server(cfg), io.registration(pane, io.seats(cfg))
        if not found:
            return found, None
        born = io.started(found["pid"])
        if server and born:
            return found, (io.team(), server, born, [found.get(key) for key in IDENTITY])
    except (No, OSError, ValueError, subprocess.SubprocessError):
        pass
    return None, None


def deliver(io, /, cfg, pane, line, before_enter=None, *, seen, agent=None):
    """Return None when delivered, else why not. After UNCERTAIN the line must not be sent again.
    before_enter claims the delivery. It runs once, right before the first byte or Enter.
    seen is the caller's last observation. A session seen with a message channel is never typed to unless it is unchanged."""
    def typed():
        return io.type_line(cfg, pane, line, before_enter=before_enter)

    send = _channel(agent, line)
    if not send:
        return typed()
    found, target = _target(io, cfg, pane)
    if found is None:
        return CHANGED if seen.get("message_channel") or seen.get("_continuation") else typed()
    if not found or found["sessionId"] != seen.get("session") or found.get("_continuation") != seen.get("_continuation"):
        return CHANGED
    channel, status = bool(found.get("messagingSocketPath")), found.get("status") or "unknown"
    if (seen.get("message_channel") and not channel) or (channel and status != seen.get("state")):
        return CHANGED
    if status != "idle":
        return typed()
    draft = io.composer(cfg, pane)
    if draft != "":
        return "no input line is to be seen" if draft is None else "a text stands in its input line"
    return _send(io, cfg, pane, line, before_enter, send, found, target, typed)


def _send(io, cfg, pane, line, before_enter, send, found, target, typed):
    """Trust the sender's answer only as far as its claim supports it."""
    claimed, stopped = False, None

    def ready():
        return _target(io, cfg, pane)[1] == target and io.composer(cfg, pane) == ""

    def claim():
        nonlocal claimed, stopped
        try:
            if claimed or not ready():
                raise Changed
            if before_enter:
                before_enter()
        except Exception as error:
            stopped = error
            raise
        claimed = True
        return ready                # repeat the checks without claiming again

    try:
        result = send(found, line, claim, cfg["meta"]["project"])
    except Exception as error:
        if not claimed and error is stopped and not isinstance(error, Changed):
            raise                   # the caller's own reason to cancel
        result = "failed"
    if claimed:
        return None if result == "" else UNCERTAIN      # the sender's own text can name the socket, so it goes no further
    if type(result) is str and result or result is None and stopped:
        return CHANGED if stopped else REFUSED
    if result is None:
        return typed()
    if before_enter:                # it claims success without a claim: keep one, so that nothing sends it again
        before_enter()
    return UNCERTAIN


def inbox(deliver_line, cfg, pane, seen, line, ready, agent):
    """Driver result for a fixed inbox wake. Recheck the claim just before input."""
    def before_enter():
        if not ready():
            raise Changed

    why = deliver_line(cfg, pane, line, before_enter=before_enter, seen=seen, agent=agent)
    if why is None:
        return True
    return why if why in UNSENT else None
