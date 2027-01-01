"""Prefer the state, model and context that Codex itself reports in the team folder over a reading of its screen."""

import json
import os
import re
import stat
import subprocess
import time

from agents import codex_input, codex_layout, terminal_read
from agents.claude_probe import process_started, process_started_at as _started_at
from agents.codex_provider import RELAY, builtin_overrides
from domain.model_roles import MODEL_ID
from domain.values import PLAIN


SOURCE = "snapshot"                 # a model with this source is for display, never for roles
MAX_AGE = 15
_LIMIT = 1 << 16
_SERVER = re.compile(r"mcp_servers\.([A-Za-z0-9_-]+)\.(command|args)=(.+)", re.S)
_RELAY = str(RELAY)
# The run states of the Codex status schema. Any other one is unknown.
_RUN_STATES = {"ready": "idle", "starting": "busy", "working": "busy", "thinking": "busy", "waiting": "busy"}
# SessionStart proves neither: Codex also sends it for a compaction and at the start of a turn.
_EVENTS = {"SessionStart": None, "UserPromptSubmit": "busy", "Stop": "idle"}
_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}


def _process(tmux, cfg, pane):
    """The foreground Codex of the pane now: PID, birth token, arguments and environment."""
    root, tty = terminal_read.pane_process(tmux, cfg, pane)
    table = codex_input.process_table(
        lambda *words: subprocess.run(words, capture_output=True, text=True, check=True, timeout=10).stdout)
    pid = codex_input.foreground(int(root), tty.replace("/dev/", "", 1), table)[0]
    argv, entries = codex_layout._invocation(pid)
    birth = process_started(pid)
    if not birth:
        raise ValueError("process start unavailable")
    return pid, birth, list(map(os.fsdecode, argv)), list(map(os.fsdecode, entries))


def identity(tmux, cfg, pane, folder):
    """The process in this pane. Its thread is known only from the screen or its status."""
    return (*_process(tmux, cfg, pane)[:2], None)


def _relay(args):
    """Split the launcher's relay from the front of the arguments: the snapshot path or None, and the rest."""
    found, names, rest = {}, set(), args
    while rest[:1] == ["-c"] and (option := _SERVER.fullmatch("".join(rest[1:2]))) and option[2] not in found:
        try:
            found[option[2]] = json.loads(option[3])
        except (ValueError, RecursionError):
            return None, args
        names.add(option[1])
        rest = rest[2:]
    words = found.get("args")
    if (len(names) != 1 or not isinstance(found.get("command"), str)
            or not isinstance(words, list) or len(words) < 4 or not all(isinstance(word, str) for word in words)
            or words[:2] != ["-u", _RELAY] or not codex_layout._absolute(words[2])):
        return None, args
    if names == {"aem_status"}:
        prefix = builtin_overrides(words[2])
        if args[:len(prefix)] != prefix:
            return None, args
        return words[2], args[len(prefix):]
    return words[2], rest


def _claims(cfg, pane):
    claims = [name for name, member in cfg["members"].items() if member.get("pane") == pane]
    claims.extend(name for name, at in cfg["meta"].get("lead_panes", {}).items() if at == pane)
    return claims


def _owns(cfg, pane, who, markers):
    """This pane is of `who` alone. AEM finds a member without a configured pane by its process marker."""
    claims = _claims(cfg, pane)
    if who in cfg["members"]:
        return markers == [who] and claims == ([who] if cfg["members"][who].get("pane") else [])
    return markers == [""] and claims == [who]


def _path(cfg, pane, argv, entries, env):
    """The snapshot that the launch arguments name, if it belongs to the owner of this pane in this team."""
    path, rest = _relay(argv[1:])
    scope = {key: [entry.partition("=")[2] for entry in entries if entry.startswith(key + "=")]
             for key in ("ENG_MEMBER", "ENG_DIR")}
    markers, folders = scope["ENG_MEMBER"], scope["ENG_DIR"]
    if (not path or tuple(rest[:2]) != codex_layout.LAUNCH_OPTIONS or len(folders) != 1
            or not codex_layout._launch_tail(rest[2:], scope, env)):
        return None
    where, name = os.path.split(path)
    who, extension = os.path.splitext(name)
    mine = os.path.realpath(env.get("ENG_DIR") or folders[0]) == os.path.realpath(folders[0])
    good = (mine and extension == ".json" and os.path.realpath(where) == os.path.join(os.path.realpath(folders[0]), "status")
            and not os.path.islink(path) and _owns(cfg, pane, who, markers))
    return path if good else None


def _read(path, started):
    """The recent file of this user, written since this process started, and its time."""
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022
                or info.st_size > _LIMIT or info.st_mtime <= started or not 0 <= time.time() - info.st_mtime <= MAX_AGE):
            return None
        return json.loads(file.read(_LIMIT + 1)), info.st_mtime


def _saved(path, started):
    """One missing or malformed file must not hide the other one."""
    try:
        return path and _read(path, started)
    except (OSError, ValueError, RecursionError):
        return None


def _number(value, kind=(int, float)):
    return isinstance(value, kind) and not isinstance(value, bool) and value >= 0


def metrics(data):
    """The thread and its available metrics. A malformed field rejects the snapshot."""
    try:
        thread = data["thread"]
        model, context = thread["model"], thread["usage"]["context"]
        display = model["display_name"]
        if not isinstance(display, str) or not isinstance(context, dict):
            return None
        name = model["id"] if "id" in model else display.replace(" ", "-")
        effort = model.get("reasoning_level")
        used = context.get("used_percentage")
        valid = (re.fullmatch(codex_input.THREAD_ID, thread["id"]) and MODEL_ID.fullmatch(name)
                 and isinstance(thread["agent"]["state"], str)
                 and (effort is None or effort in _EFFORTS)
                 and ("used_tokens" not in context or _number(context["used_tokens"], int))
                 and ("context_window_size" not in context or (_number(context["context_window_size"], int)
                                                               and context["context_window_size"] > 0))
                 and ("used_percentage" not in context or (_number(used) and used <= 100)))
    except (KeyError, TypeError):
        return None
    if not valid:
        return None
    found = {"model": name.lower()}
    if effort is not None:
        found["effort"] = effort
    if used is not None:
        found["context_left"] = int(100 - used)
    for key, field in (("used_tokens", "context_used_tokens"), ("context_window_size", "context_window_size")):
        if key in context:
            found[field] = context[key]
    return thread["id"], found


def _shows(seen, thread, below):
    """A provider draws the footer, so a UUID there proves nothing. But another one may mean another thread."""
    return seen.get("session", thread) == thread and not set(re.findall(codex_input.THREAD_ID, below)) - {thread}


def prefer(seen, thread, found, below):
    """The values of the snapshot instead of those on the screen. None drops one that no longer fits.
    A model that the screen confirms keeps the screen as its source. Any other one is for display only."""
    if not _shows(seen, thread, below):
        return {}
    added = dict(found)
    if seen.get("model") != found["model"]:
        added["model_source"] = SOURCE
        if "effort" in seen:
            added.setdefault("effort", None)        # it belongs to the model on the screen
    return added


def _event_file(folder, thread):
    return os.path.join(folder, "status", f"codex-{thread}.event.json")


def _event(cfg, pane, entries, env, thread, started):
    """Time and state of the latest lifecycle event of this thread, if the pane's owner in this team runs it."""
    scope = {key: [entry.partition("=")[2] for entry in entries if entry.startswith(key + "=")]
             for key in ("ENG_MEMBER", "ENG_DIR")}
    markers, folders = scope["ENG_MEMBER"], scope["ENG_DIR"]
    leads = cfg["meta"].get("lead_panes", {})
    who = markers[0] if any(markers) else next((name for name in leads if leads[name] == pane), None)
    if (len(folders) != 1 or os.path.realpath(env.get("ENG_DIR") or folders[0]) != os.path.realpath(folders[0])
            or not _owns(cfg, pane, who, markers)):
        return None
    saved = _saved(_event_file(folders[0], thread), started)
    if not saved:
        return None
    try:
        data, written = saved
        at = data["at"]
        good = data["session_id"] == thread and type(at) is int and int(started) <= at <= written
        return (written, _EVENTS[data["event"]]) if good else None
    except (KeyError, TypeError):
        return None


def _latest(signals):
    """The newest signal alone counts. An unknown one proves nothing, and neither does what came before it."""
    return max(signals, key=lambda signal: signal[0])[1] if signals else None


def _recent(path):
    try:
        return 0 <= time.time() - os.lstat(path).st_mtime <= MAX_AGE
    except OSError:
        return False


def _needed(seen, folder, cfg, pane):
    """Reading the process is worth it if a snapshot or an event may say more than the screen."""
    if not {"model", "effort", "context_left"} <= seen.keys():
        return True
    if not folder:
        return False
    if "session" not in seen:
        return True
    if seen["state"] in ("idle", "busy") and _recent(_event_file(folder, seen["session"])):
        return True
    # The built-in relay can draw a verified footer. Only the process can identify an unplaced member.
    owners = _claims(cfg, pane) or [name for name, member in cfg["members"].items() if not member.get("pane")]
    return any(_recent(os.path.join(folder, "status", name + ".json")) for name in owners)


def observed_metrics(tmux, cfg, pane, seen, below, *, bound=None):
    """The reported state in place of idle or busy, and the reported metrics. {} without a fresh signal of the same process.
    Drafts, dialogs, copy mode, a shell and an unreadable screen keep their state.
    Only the standalone adapter supplies bound (pid, birth, thread) to request a display label."""
    folder = os.environ.get("ENG_DIR")
    try:
        if seen["state"] == "gone" or not _needed(seen, folder, cfg, pane):
            return {}
        if folder and not os.path.isdir(os.path.join(folder, "status")):
            return {}
        process = _process(tmux, cfg, pane)
        started = _started_at(process[1])
        path = _path(cfg, pane, *process[2:], os.environ)
        saved = _saved(path, started)
        found = saved and metrics(saved[0])
        added, signals, thread = {}, [], seen.get("session")
        if found and _shows(seen, found[0], below):
            thread = found[0]
            added = prefer(seen, *found, below)
            if bound and bound == (*process[:2], thread) and seen.get("session") == thread:
                name = saved[0]["thread"].get("name")
                if isinstance(name, str) and PLAIN.fullmatch(name):
                    added["session_name"] = name
            signals.append((saved[1], _RUN_STATES.get(saved[0]["thread"]["agent"]["state"])))
            # Keep the member's counter separate from session, which can authorize delivery and rotation.
            if "session" not in seen and "ENG_MEMBER=" not in process[3]:
                added["_usage_session"] = thread
        elif found and seen.get("session") and "ENG_MEMBER=" not in process[3]:
            added["_usage_session"] = ""    # conflicting thread evidence
        if thread and (event := _event(cfg, pane, process[3], os.environ, thread, started)):
            signals.append(event)
        if seen["state"] in ("idle", "busy") and (state := _latest(signals)):
            added["state"] = state
        return added if added and _process(tmux, cfg, pane) == process else {}
    except (AttributeError, KeyError, OSError, ValueError, RecursionError, StopIteration, subprocess.SubprocessError):
        return {}
