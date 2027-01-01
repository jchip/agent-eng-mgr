"""Claude sessions and kernel process identity."""

import ctypes
import glob
import json
import os
import re
import stat
import sys
import time

from agents.claude_transcript import _EFFORT_LEVELS

_STATUSLINE_LIMIT = 64 << 10


def _private(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        os.close(fd)
        raise OSError("untrusted session file")
    return fd


def _registrations():
    for file in glob.glob(os.path.expanduser("~/.claude/sessions/*.json")):
        try:
            with open(file, encoding="utf-8", opener=_private) as f:
                s = json.load(f)
                written = os.fstat(f.fileno()).st_mtime
            if (type(s["pid"]) is int and s["pid"] > 0 and os.path.basename(file) == f"{s['pid']}.json"
                    and isinstance(s["sessionId"], str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", s["sessionId"])):
                s.pop("_continuation", None)
                s["_registered_at"] = written
                yield s
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            continue


def sessions(seat):
    """Placement and pane pins always refer to the process in the pane."""
    for s in _registrations():
        at, steps = seat(s["pid"])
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


def _continued(session):
    """Use the latest main continuation in each tail. Conflicting targets are unsafe."""
    targets = set()
    for file in glob.glob(os.path.expanduser(f"~/.claude/projects/*/{session}.jsonl")):
        try:
            with open(file, "rb", opener=_private) as f:
                f.seek(max(0, f.seek(0, 2) - (4 << 20)))
                tail = f.read()
            if b'"continued-in"' not in tail:
                continue
            for line in reversed(tail.splitlines()):
                if b'"continued-in"' not in line:
                    continue
                row = json.loads(line)
                if isinstance(row, dict) and row.get("type") == "continued-in" and not row.get("isSidechain"):
                    target = row.get("continuedInSessionId")
                    targets.add(target if isinstance(target, str) else "")
                    break
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            return ""
    if targets:
        return targets.pop() if len(targets) == 1 else ""


def _background(target, direct, started):
    matches, prefixes = [], []
    for s in _registrations():
        if s.get("kind") != "bg":
            continue
        job = s.get("jobId")
        exact = job == target if direct else s["sessionId"] == target
        if not exact and (direct or not isinstance(job, str) or not job or not target.startswith(job)):
            continue
        if birth := started(s["pid"]):
            (matches if exact else prefixes).append((s, birth))
    candidates = matches or prefixes
    return candidates[0] if len(candidates) == 1 else (None, None)


def _step(s, birth):
    return dict(pin=pin(s), birth=birth, session=s["sessionId"], job=s.get("jobId"),
                parked=s.get("parkedJobId"), name=s.get("name") if isinstance(s.get("name"), str) else None)


def registration(sessions, /, pane, seat, *, started=None):
    """Resolve the pane owner's active session. An empty dict means a broken continuation."""
    found = [(-steps, s.get("statusUpdatedAt") or 0, s["sessionId"], s) for at, steps, s in sessions(seat) if at == pane]
    if not found:
        return None
    current = max(found, key=lambda f: f[:3])[3]
    started = started or process_started
    path, visited = [], set()
    while True:
        direct = current.get("parkedJobId") is not None
        target = current["parkedJobId"] if direct else _continued(current["sessionId"])
        if target is None:
            return dict(current, _continuation=path) if path else current
        if not isinstance(target, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", target):
            return {}
        visited.add(current["pid"])
        if not path:
            birth = started(current["pid"])
            if not birth:
                return {}
            path.append(_step(current, birth))
        current, birth = _background(target, direct, started)
        if not current or current["pid"] in visited or seat(current["pid"])[0] not in (None, pane):
            return {}
        path.append(dict(_step(current, birth), target=target))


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


def _hook_state(s, folder, pane, identity, now=None):
    """Fallback to a valid current matching project hook record for a verified session."""
    if not folder or not isinstance(identity, (list, tuple)) or len(identity) != 5:
        return None
    pid, birth, registered, place, _ = identity
    if type(pid) is not int or pid <= 0 or not birth or (pid, registered, place) != (s.get("pid"), s.get("procStart"), pane):
        return None
    from agents import integration_check, lifecycle

    try:
        session = lifecycle.safe_id(s.get("sessionId"))
        times = [s[key] for key in ("sessionSince", "startedAt", "statusUpdatedAt") if s.get(key) is not None]
        if any(type(at) not in (int, float) or not 0 <= at < float("inf") for at in times):
            return None
        born = process_started_at(birth)
        now = time.time() if now is None else now
        earliest_birth = born - int(sys.platform.startswith("linux"))
        if not 0 < born <= now or not earliest_birth <= s.get("_registered_at", now) <= now:
            return None
        if not (team_dir := folder() if callable(folder) else folder):
            return None
        min_at = max([born, *(at / 1000 for at in times)])
        with integration_check.open_status(team_dir) as (_, status):
            payload, mtime = integration_check._read(status, f"claude-{session}.event.json", min_at, now)
        if not integration_check._event("claude", session, payload, min_at, mtime) or payload["at"] < min_at:
            return None
    except (*integration_check._BAD, OverflowError, StopIteration):
        return None
    event, at = payload["event"], float(payload["at"])
    if (event == "UserPromptSubmit" or payload.get("background_task_count", 0) > 0
            or payload.get("session_cron_count", 0) > 0):
        return "busy", at
    if payload.get("fully_idle", event == "Stop"):
        return "idle", at
    return None


def _shell_process(s, state, identity, locate):
    """Optional fields of a `shell` reading. A failed check leaves the reading as it was."""
    if state != "shell" or not identity:
        return {}
    try:
        pid, birth = identity[0], identity[1]
        # A process born after the session file was written has only reused its PID.
        if not process_started_at(birth) <= s.get("_registered_at", 0):
            return {}
        from agents import claude_shell
        found = claude_shell.background(pid, birth)
    except (OSError, TypeError, ValueError, IndexError, KeyError, OverflowError, StopIteration):
        return {}
    return found if found and locate() == s else {}


def claude(sessions, model_process, last_step, /, pane, seat, *, started=None, folder=None):
    """The state of the Claude Code session whose program runs in this pane."""
    def locate():
        return registration(sessions, pane, seat, started=started)

    s = locate()
    if s is None:
        return dict(state="gone", since=None, used=0)
    if not s:
        return dict(state="unknown", since=None, used=0)
    updated = s.get("statusUpdatedAt")
    # Milliseconds. Absent, null and 0 mean no time. A huge integer can't be divided, so the bound is a float's.
    timed = type(updated) in (int, float) and 0 <= updated <= sys.float_info.max
    since = updated / 1000 if timed and updated else None
    state = s.get("status") if isinstance(s.get("status"), str) and s.get("status") else "unknown"
    if state == "idle" and updated is not None and not timed:
        state = "unreadable"        # an idle claim from a damaged record is not proof of an idle session
    name = s.get("name") if isinstance(s.get("name"), str) else None
    out = dict(state=state, since=since, used=0, session=s["sessionId"], name=name)
    if s.get("_continuation"):
        out["_continuation"] = s["_continuation"]
    if s.get("messagingSocketPath"):
        out["message_channel"] = True
    identity = model_process(pane, s)
    if identity:
        out["_model_identity"] = identity
        if (state == "unknown" and (fallback := _hook_state(s, folder, pane, identity))
                and locate() == s and model_process(pane, s) == identity):
            # Hooks report activity without changing native delivery or session evidence.
            out["hook_state"], out["hook_since"] = fallback
    out.update(_shell_process(s, state, identity, locate))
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
    if folder is not None:
        from agents import claude_snapshot
        claude_snapshot.apply(out, s, folder, started=started)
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


def process_started_at(birth):
    """Convert the kernel birth token to a wall-clock lower bound for usable signals."""
    if sys.platform == "darwin":
        return birth[0] + birth[1] / 1e6
    with open("/proc/stat", encoding="ascii") as file:
        boot = next(int(row.split()[1]) for row in file if row.startswith("btime "))
    return boot + 1 + int(birth[1]) / os.sysconf("SC_CLK_TCK")      # the boot time is cut to a full second


def model_process(process_started, /, pane, session):
    """A live process and birth token distinguish a clear from a replacement."""
    pid = session.get("pid")
    if type(pid) is not int or pid <= 0:
        return None
    started = process_started(pid)
    return [pid, started, session.get("procStart"), pane, session.get("name")] if started else None
