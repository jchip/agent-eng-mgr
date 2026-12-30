"""Claude sessions and kernel process identity."""

import ctypes
import glob
import json
import os
import re
import stat
import sys

from agents.claude_transcript import _EFFORT_LEVELS

_STATUSLINE_LIMIT = 64 << 10


def sessions(seat):
    """All Claude Code sessions in the team's panes: (pane, steps up to the pane's first program, session)."""
    for file in glob.glob(os.path.expanduser("~/.claude/sessions/*.json")):
        try:
            with open(file, encoding="utf-8") as f:
                s = json.load(f)
            at, steps = seat(s["pid"])
            s["sessionId"], s.get
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        if at:
            yield at, steps, s


def tops(sessions, /, seat):
    """{pane: its session}. One that a session started itself is further from the pane and doesn't count."""
    best = {}
    for at, steps, s in sessions(seat):
        if at not in best or steps < best[at][0]:
            best[at] = (steps, s)
    return {at: s for at, (_, s) in best.items()}


def pin(s):
    """Identify a session even when its PID is reused."""
    return [s["pid"], s.get("procStart")]


def registration(sessions, /, pane, seat):
    """The session file of the program that runs in this pane. One that it started itself is further from the pane."""
    found = [(-steps, s.get("statusUpdatedAt") or 0, s["sessionId"], s) for at, steps, s in sessions(seat) if at == pane]
    return max(found, key=lambda f: f[:3])[3] if found else None


def statusline_model(file, session, written, known_model):
    """Read the optional model and effort pair for this exact transcript revision."""
    try:
        with open(file + ".cache.json", "rb", opener=lambda path, flags: os.open(
                path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as cache:
            info = os.fstat(cache.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _STATUSLINE_LIMIT:
                return {}
            raw = cache.read(_STATUSLINE_LIMIT + 1)
        if len(raw) > _STATUSLINE_LIMIT:
            return {}
        data = json.loads(raw)
        payload = data["statusline-input"]
        if payload["session_id"] != session or payload["transcript_path"] != file:
            return {}
        model, effort = payload["model"]["id"], payload["effort"]["level"]
        if (not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}", model)
                or effort not in _EFFORT_LEVELS or (known_model and model != known_model)):
            return {}
        modified = data["lastModified"]
        expected = written.st_mtime_ns / 1_000_000
        if type(modified) not in (int, float) or not expected - .001 <= modified <= expected + .001:
            return {}  # milliseconds, allowing one microsecond for producer rounding
        current = os.stat(file)
        if (os.path.samestat(written, current) and current.st_mtime_ns == written.st_mtime_ns
                and current.st_size == written.st_size):
            return {"model": model, "effort": effort}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return {}


def claude(sessions, model_process, last_step, /, pane, seat):
    """The state of the Claude Code session whose program runs in this pane."""
    s = registration(sessions, pane, seat)
    if not s:
        return dict(state="gone", since=None, used=0)
    since = s["statusUpdatedAt"] / 1000 if s.get("statusUpdatedAt") else None
    state = s.get("status") if isinstance(s.get("status"), str) and s.get("status") else "unknown"
    name = s.get("name") if isinstance(s.get("name"), str) else None
    out = dict(state=state, since=since, used=0, session=s["sessionId"], name=name)
    if s.get("messagingSocketPath"):
        out["message_channel"] = True
    identity = model_process(pane, s)
    if identity:
        out["_model_identity"] = identity
    steps, transcripts = [], []
    for file in glob.glob(os.path.expanduser(f"~/.claude/projects/*/{s['sessionId']}.jsonl")):
        try:
            transcripts.append((file, os.stat(file)))
        except OSError:
            pass  # Incomplete timestamps rule out the cache, even for other files.
        step = last_step(file)
        steps.append(step)
        out.update({k: v for k, v in step.items() if k not in ("model", "effort", "_model_at")}, wrote=os.path.getmtime(file))
    latest = max((step for step in steps if step.get("model")), key=lambda step: step.get("_model_at", 0), default={})
    out.update({k: latest[k] for k in ("model", "effort") if k in latest})
    if transcripts and len(transcripts) == len(steps) and "effort" not in out:
        file, written = max(transcripts, key=lambda item: item[1].st_mtime_ns)
        if sum(info.st_mtime_ns == written.st_mtime_ns for _, info in transcripts) == 1:
            out.update(statusline_model(file, s["sessionId"], written, out.get("model")))
    for key in ("user_prompt", "session_started_at"):
        out.pop(key, None)
    return {**out, **session_evidence(s, state, steps)}


def session_evidence(s, state, steps):
    """Join what the session file and its transcripts say about prompts and the start of this session."""
    prompts = [step.get("user_prompt") for step in steps]
    if not steps and state == "idle" and not s.get("promptedAt") and transcripts_readable():
        prompts = [False]           # a new session has no transcript before its first prompt
    out = {}
    if True in prompts:
        out["user_prompt"] = True
    elif prompts and None not in prompts:
        out["user_prompt"] = False
    # sessionSince is set by /clear. A resumed session is older than its process, and its transcript shows that.
    since = s.get("sessionSince") or s.get("startedAt")
    starts = [step.get("session_started_at") for step in steps]
    if type(since) in (int, float) and since > 0 and None not in starts:
        out["session_started_at"] = min([since / 1000, *starts])
    return out


def transcripts_readable():
    """True when a missing transcript is really missing."""
    try:
        with os.scandir(os.path.expanduser("~/.claude/projects")) as found:
            return all(os.access(e.path, os.R_OK | os.X_OK) for e in found if e.is_dir())
    except OSError:
        return False


class ProcessInfo(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint32) for name in (
        "flags", "status", "xstatus", "pid", "ppid", "uid", "gid", "ruid", "rgid", "svuid", "svgid", "reserved")]
    _fields_ += [("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32)]
    _fields_ += [(name, ctypes.c_uint32) for name in ("nfiles", "pgid", "pjobc", "tdev", "tpgid", "nice")]
    _fields_ += [("start_sec", ctypes.c_uint64), ("start_usec", ctypes.c_uint64)]


def process_started(pid):
    """Return a kernel process-birth token, or None when it cannot be verified."""
    try:
        if sys.platform == "darwin":
            info = ProcessInfo()
            proc = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
            size = proc(ctypes.c_int(pid), ctypes.c_int(3), ctypes.c_uint64(0), ctypes.byref(info), ctypes.sizeof(info))
            return [info.start_sec, info.start_usec] if size == ctypes.sizeof(info) and info.pid == pid and info.start_sec else None
        if sys.platform.startswith("linux"):
            with open(f"/proc/{pid}/stat", encoding="ascii") as f:
                started = f.read().rsplit(")", 1)[1].split()[19]
            with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
                boot = f.read().strip()
            return [boot, started] if boot and started.isdigit() else None
    except (OSError, ValueError, IndexError, AttributeError):
        pass
    return None


def model_process(process_started, /, pane, session):
    """A live process and birth token distinguish a clear from a replacement."""
    pid = session.get("pid")
    if type(pid) is not int or pid <= 0:
        return None
    started = process_started(pid)
    return [pid, started, session.get("procStart"), pane, session.get("name")] if started else None
