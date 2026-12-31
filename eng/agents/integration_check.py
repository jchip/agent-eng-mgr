"""Summarize recorded project signals without treating them as live session state."""

from contextlib import ExitStack, contextmanager
import os
import stat
import time

from agents import codex_snapshot, lifecycle, statusline


_LIMIT = 1 << 16
_BAD = (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError)
_COUNTS = {"background_task_count", "session_cron_count"}
_EVENT_FIELDS = {"session_id", "event", "at", "turn_id", "fully_idle"}


def _ancestors(path, stack):
    dirs = [stack.enter_context(statusline.directory(path.anchor))]
    for part in path.parts[1:]:
        dirs.append(stack.enter_context(statusline.directory(part, dirs[-1])))
    return dirs


def _read(folder, name, since, now):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags, dir_fd=folder)
    try:
        info = os.fstat(fd)
        statusline.check_owned(info, stat.S_ISREG)
        if info.st_nlink != 1 or info.st_size > _LIMIT or not since <= info.st_mtime <= now:
            raise ValueError("untrusted signal")
        with open(fd, "rb", closefd=False) as stream:
            data = stream.read(_LIMIT + 1)
    finally:
        os.close(fd)
    if len(data) > _LIMIT:
        raise ValueError("oversized signal")
    payload = statusline.decode_payload(data)
    if not isinstance(payload, dict):
        raise ValueError("invalid signal")
    return payload, info.st_mtime


def _identity(fd):
    info = os.fstat(fd)
    return info.st_dev, info.st_ino


def _matches_workspace(payload, team):
    workspace = statusline.project_path(payload["workspace"]["project_dir"])
    with ExitStack() as stack:
        for project in reversed(_ancestors(workspace, stack)):
            try:
                with statusline.directory(".temp", project, owned=True) as temp:
                    with statusline.directory("eng-mgr", temp, owned=True) as found:
                        info = os.stat("team.json", dir_fd=found, follow_symlinks=False)
                        statusline.check_owned(info, stat.S_ISREG)
                        statusline.check_owned(os.fstat(project), stat.S_ISDIR)
                        return _identity(found) == team
            except FileNotFoundError:
                try:
                    os.stat(".git", dir_fd=project, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                return False
    return False


def _codex_ids(config):
    meta = config.get("meta", {})
    return {who for who, member in config.get("members", {}).items() if member.get("agent") == "codex"} | {
        who for who in meta.get("lead", []) if meta.get("lead_agents", {}).get(who) == "codex"
    }


def _event(agent, session, payload, since, mtime):
    event, at = payload["event"], payload["at"]
    fields = _EVENT_FIELDS | _COUNTS if agent == "claude" else _EVENT_FIELDS
    if (payload["session_id"] != session or event not in lifecycle.HOOKS[agent][2] or payload.keys() - fields
            or type(at) is not int or not int(since) <= at <= int(mtime)
            or ("fully_idle" in payload and type(payload["fully_idle"]) is not bool)):
        return None
    if "turn_id" in payload:
        lifecycle.safe_id(payload["turn_id"])
    if any(type(payload[key]) is not int or payload[key] < 0 for key in payload.keys() & _COUNTS):
        return None
    return at, mtime, event


def _signals(agent, team, status, since, now):
    codex_ids = set()
    if agent == "codex":
        try:
            config, _ = _read(team, "team.json", 0, now)
            codex_ids = _codex_ids(config)
        except _BAD:
            pass
    sessions, events = set(), []
    prefix = agent + "-"
    for name in os.listdir(status):
        if not name.endswith(".json"):
            continue
        stem = name.removesuffix(".json")
        session = stem[len(prefix):] if stem.startswith(prefix) else ""
        hook = session.endswith(".event")
        status_id = stem if agent == "codex" else session
        try:
            if hook and statusline.SAFE_ID.fullmatch(session := session.removesuffix(".event")):
                payload, mtime = _read(status, name, since, now)
                if event := _event(agent, session, payload, since, mtime):
                    events.append(event)
            elif not hook and statusline.SAFE_ID.fullmatch(status_id):
                if agent == "codex" and status_id in codex_ids:
                    payload, _ = _read(status, name, since, now)
                    if found := codex_snapshot.metrics(payload):
                        sessions.add(found[0])
                elif agent != "codex":
                    payload, _ = _read(status, name, since, now)
                    if payload[statusline.SESSION_KEYS[agent]] == session and _matches_workspace(payload, _identity(team)):
                        sessions.add(session)
        except _BAD:
            continue
    return sessions, events


def _count(number):
    return f"{number} session{'s' if number != 1 else ''}"


@contextmanager
def open_status(folder):
    """Hold the trusted team folder and its status directory open."""
    path = statusline.project_path(os.fspath(folder))
    with ExitStack() as stack:
        team = _ancestors(path, stack)[-1]
        statusline.check_owned(os.fstat(team), stat.S_ISDIR)
        info = os.stat("team.json", dir_fd=team, follow_symlinks=False)
        statusline.check_owned(info, stat.S_ISREG)
        with statusline.directory("status", team, owned=True) as status:
            yield team, status


def summary(agent, folder, since=0) -> str:
    """Count trusted records in this team's status directory from the given timestamp."""
    now = time.time()
    try:
        if agent not in lifecycle.HOOKS or not 0 <= since < float("inf"):
            return "status unavailable, hooks unavailable"
        with open_status(folder) as (team, status):
            sessions, events = _signals(agent, team, status, since, now)
    except FileNotFoundError:
        sessions, events = set(), []
    except _BAD:
        return "status unavailable, hooks unavailable"
    absent = "provider snapshot absent (optional)" if agent == "codex" else "awaiting"
    hooks = f"{_count(len(events))} ({max(events)[2]})" if events else "awaiting"
    return f"status {_count(len(sessions)) if sessions else absent}, hooks {hooks}"
