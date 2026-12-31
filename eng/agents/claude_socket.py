"""Deliver one fixed command through a Claude session's own messaging socket. See notes/claude-socket.md."""
import glob
import json
import os
import re
import secrets
import socket
import stat
import struct
import sys
import time

from domain.values import FixedLine

PROTOCOL = 1
IO_TIMEOUT = 2                  # seconds for connecting and for writing
RECEIPT_TIMEOUT = 5             # seconds for the session to record the message
READ_MOST = 4 << 20             # bytes of new transcript searched for the receipt
_SESSION = re.compile(r"[A-Za-z0-9-]{1,80}")
_SAME = ("pid", "procStart", "sessionId", "messagingSocketPath", "peerProtocol", "kind", "jobId", "parkedJobId")
_PROJECT = r"\([\w .-]{1,60}\)"
_ATTEMPT = r"(?:\[[0-9a-f]{12}\] )?"
_NAMED = re.compile(rf'<cross-session-message from-name="AEM(?:">\n{_PROJECT} {_ATTEMPT}| {_PROJECT}">\n)'
                    r'(Run: [^\n]+)\n</cross-session-message>')
UNCERTAIN = "sent to the Claude socket, but the session recorded no receipt"


def named(line, project):
    """The line in Claude's own envelope for peer messages. It names AEM and claims no address, session or mode."""
    name = re.sub(r"[^\w .-]", "-", project)[:60]
    return f'<cross-session-message from-name="AEM">\n({name}) [{secrets.token_hex(6)}] {line}\n</cross-session-message>'


def unnamed(text):
    """Read current and historical envelopes for session evidence. Leave other text alone."""
    match = _NAMED.fullmatch(text)
    return match[1] if match and FixedLine.is_fixed(match[1]) else text


def send(session, line, before_send, project):
    """None: no supported endpoint, nothing was sent. "": the session recorded the message. Other text: a failure.
    before_send() claims once before the first byte and may return a guard for one next retry."""
    if type(line) is not FixedLine:
        raise TypeError("expected a fixed line")
    path = session.get("messagingSocketPath")
    if not line.startswith("Run: ") or not path or session.get("peerProtocol") != PROTOCOL or not hasattr(socket, "AF_UNIX"):
        return None
    if session.get("parkedJobId") is not None:
        return "the Claude session is parked"
    attempts = []
    for attempt in range(2):
        text = named(line, project)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as link:
            why, before = _prepare(link, session, path)
            if not attempt:
                if why:
                    return why
                ready = before_send()
            else:
                safe = not why and ready()
                if _received(session, attempts, 0):         # the first receipt may have arrived during the checks
                    return ""
                if safe is not True:
                    return UNCERTAIN
            attempts.append((text, before))
            try:
                link.sendall((json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n").encode())
                link.shutdown(socket.SHUT_WR)
            except OSError:
                ready = None                               # a receipt can still confirm a partial write
        if _received(session, attempts, RECEIPT_TIMEOUT):
            return ""
        if " next --dir " not in line or not callable(ready):
            break
    return UNCERTAIN


def _prepare(link, session, path):
    """Check the registered peer on each connection and mark the transcript ends before sending."""
    if why := _untrusted(session, path):
        return why, None
    try:
        link.settimeout(IO_TIMEOUT)
        link.connect(path)
        if _peer(link) != (session["pid"], os.getuid()):
            return "the Claude socket belongs to another process", None
        if why := _untrusted(session, path):        # it may have changed while connecting
            return why, None
        return "", {file: os.path.getsize(file) for file in _transcripts(session)}
    except (OSError, struct.error) as error:
        return f"the Claude socket failed before sending: {type(error).__name__}", None


def _untrusted(session, path):
    """Why this registration or its socket cannot be trusted, or an empty string."""
    pid, name = session.get("pid"), session.get("sessionId")
    if type(pid) is not int or pid <= 0 or not isinstance(name, str) or not _SESSION.fullmatch(name):
        return "the Claude registration is invalid"
    if not isinstance(path, str) or "\0" in path or os.path.normpath(path) != path or not os.path.isabs(path) or not path.endswith(".sock"):
        return "the Claude socket path is invalid"
    try:
        fd = os.open(os.path.expanduser(f"~/.claude/sessions/{pid}.json"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with open(fd, encoding="utf-8") as f:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
                return "the Claude registration is not private to this user"
            now = json.loads(f.read(1 << 16))
        if any(now.get(key) != session.get(key) for key in _SAME):
            return "the Claude session changed"
        for file, kind in ((os.path.dirname(path), stat.S_ISDIR), (path, stat.S_ISSOCK)):
            st = os.lstat(file)
            if not kind(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                return "the Claude socket is not private to this user"
    except (OSError, ValueError, AttributeError) as error:
        return f"the Claude registration or socket cannot be checked: {type(error).__name__}"
    return ""


def _peer(link):
    """The kernel's (pid, uid) of the process at the other end."""
    if sys.platform == "darwin":                        # SOL_LOCAL 0, LOCAL_PEERPID 2, LOCAL_PEERCRED 1 (struct xucred)
        pid, = struct.unpack("i", link.getsockopt(0, 2, 4))
        return pid, struct.unpack_from("II", link.getsockopt(0, 1, 76))[1]
    if hasattr(socket, "SO_PEERCRED"):
        return struct.unpack("iII", link.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[:2]
    return None


def _transcripts(session):
    return glob.glob(os.path.expanduser(f"~/.claude/projects/*/{session['sessionId']}.jsonl"))


def _received(session, attempts, timeout):
    """Either attempt can be confirmed, each only by records appended after its own check."""
    end = time.monotonic() + timeout
    while True:
        for file in _transcripts(session):
            with open(file, "rb") as f:
                for text, before in attempts:
                    f.seek(before.get(file, 0))
                    if any(_receipt(row, text) for row in f.read(READ_MOST).split(b"\n")[:-1]):
                        return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)


def _receipt(row, text):
    try:
        r = json.loads(row)
        if r["type"] == "queue-operation":
            return r["operation"] == "enqueue" and r["content"] == text
        return (r["type"] == "user" and r["origin"]["kind"] == "peer" and r["origin"].get("verifiedPeerPid") == os.getpid()
                and f"\n{text}\n" in r["message"]["content"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return False
