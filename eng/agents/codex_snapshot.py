"""Fill gaps in a Codex reading from the status snapshot that its own process relays to the team folder."""

import json
import os
import re
import stat
import subprocess
import sys
import time

from agents import codex_input, codex_layout
from agents.claude_probe import process_started
from agents.codex_provider import RELAY
from domain.model_roles import MODEL_ID


SOURCE = "snapshot"                 # a model with this source is for display, never for roles
MAX_AGE = 15
_LIMIT = 1 << 16
_SERVER = re.compile(r"mcp_servers\.([A-Za-z0-9_-]+)\.(command|args)=(.+)", re.S)
_RELAY = str(RELAY)
_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}


def _process(tmux, cfg, pane):
    """The foreground Codex of the pane now: PID, birth token, arguments and environment."""
    root, tty = tmux(cfg, "display-message", "-p", "-t", pane, "#{pane_pid} #{pane_tty}").split()
    table = codex_input.process_table(
        lambda *words: subprocess.run(words, capture_output=True, text=True, check=True, timeout=10).stdout)
    pid = codex_input.foreground(int(root), tty.replace("/dev/", "", 1), table)[0]
    argv, entries = codex_layout._invocation(pid)
    birth = process_started(pid)
    if not birth:
        raise ValueError("process start unavailable")
    return pid, birth, list(map(os.fsdecode, argv)), list(map(os.fsdecode, entries))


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
    return words[2], rest


def _owns(cfg, pane, who, markers):
    """This pane is of `who` alone. AEM finds a member without a configured pane by its process marker."""
    members = {name: m.get("pane") for name, m in cfg["members"].items()}
    leads = cfg["meta"].get("lead_panes", {})
    claims = [name for at in (members, leads) for name in at if at[name] == pane]
    if who in members:
        return markers == [who] and claims == ([who] if members[who] else [])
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


def _started_at(birth):
    if sys.platform == "darwin":
        return birth[0] + birth[1] / 1e6
    with open("/proc/stat", encoding="ascii") as file:
        boot = next(int(row.split()[1]) for row in file if row.startswith("btime "))
    return boot + 1 + int(birth[1]) / os.sysconf("SC_CLK_TCK")      # the boot time is cut to a full second


def _read(path, started):
    """The file of this user, written by this process run and recent."""
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022
                or info.st_size > _LIMIT or info.st_mtime <= started or not 0 <= time.time() - info.st_mtime <= MAX_AGE):
            return None
        return json.loads(file.read(_LIMIT + 1))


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
    return thread["id"], found


def fill(seen, thread, found, below):
    """Add what the screen does not show. The screen keeps the state and every value that it shows.
    A provider draws the footer, so a UUID there proves nothing. But another one may mean another thread."""
    shown = set(re.findall(codex_input.THREAD_ID, below))
    if seen.get("session", thread) != thread or shown - {thread}:
        return {}
    added = {}
    if "context_left" in found and "context_left" not in seen:
        added["context_left"] = found["context_left"]
    if "model" not in seen:
        added.update(model=found["model"], model_source=SOURCE)
    if "effort" in found and "effort" not in seen and seen.get("model", found["model"]) == found["model"]:
        added["effort"] = found["effort"]
    return added


def observed_metrics(tmux, cfg, pane, seen, below):
    """Metrics missing in a reading of this pane, or {} without a fresh snapshot of the same process."""
    if seen["state"] == "gone" or {"model", "effort", "context_left"} <= seen.keys():
        return {}
    try:
        folder = os.environ.get("ENG_DIR")
        if folder and not os.path.isdir(os.path.join(folder, "status")):
            return {}
        process = _process(tmux, cfg, pane)
        path = _path(cfg, pane, *process[2:], os.environ)
        found = path and metrics(_read(path, _started_at(process[1])))
        if not found or _process(tmux, cfg, pane) != process:
            return {}
        return fill(seen, *found, below)
    except (AttributeError, KeyError, OSError, ValueError, RecursionError, StopIteration, subprocess.SubprocessError):
        return {}
