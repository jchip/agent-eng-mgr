"""The commands that run below an assistant's session. Arguments are read to classify and never leave this module."""
import os
from pathlib import Path
import re
import subprocess

from .claude_probe import process_started, process_started_at
from .codex_input import _NATIVE


ASSISTANTS = ("claude", "codex", "agy")
SHELLS = ("sh", "bash", "zsh", "dash", "fish")
STARTUP = 30        # only for following an assistant launcher into its native process
_PYTHON = re.compile(r"python(?:\d+(?:\.\d+)*)?", re.I)
_MCP = re.compile(r"(?:^|[-_.])mcp(?:[-_.]server(?:[-_.]|$)|$)", re.I)
_PROGRAM = Path(__file__).resolve().parents[1]
_AEM = str(_PROGRAM.parent / "aem")
_SAFE = re.compile(r"[^A-Za-z0-9._+-]")


def table():
    """{pid: (parent, words)} of every process."""
    out = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,stat=,command="], capture_output=True, text=True,
                         errors="replace", timeout=10, check=True).stdout
    found = {}
    for row in out.splitlines():
        fields = row.split(None, 3)
        if len(fields) == 4 and not fields[2].startswith("Z"):
            found[int(fields[0])] = int(fields[1]), fields[3].split()
    return found


def born(pid):
    """(identity, start time) from the kernel, so a reused PID is another process. None when unknown."""
    birth = process_started(pid)
    return (f"{pid}:{birth[0]}:{birth[1]}", process_started_at(birth)) if birth else None


def program(words):
    return _SAFE.sub("", os.path.basename(words[0]).lstrip("-"))[:32] or "process"


def _is_assistant(words, names, *, launcher=False):
    name = os.path.basename(words[0]).removesuffix(".exe")
    if name in ("node", "bun") and len(words) > 1:
        name = re.sub(r"\.[cm]?js$", "", os.path.basename(words[1]))
    if name in names or ("codex" in names and _NATIVE.fullmatch(name)):
        return True
    return not launcher and any(name.startswith(agent + "-") for agent in names)


def _entry(words):
    """The executable or the program it interprets. Never search arguments passed to that program."""
    name = os.path.basename(words[0])
    if _PYTHON.fullmatch(name):
        args = iter(words[1:])
        for arg in args:
            if arg == "--":
                return next(args, "")
            if arg == "-m":
                return next(args, "").replace(".", "-")
            if not arg.startswith("-"):
                return arg
            if not re.fullmatch(r"-[BEsSIuOq]+", arg):
                break
        return ""
    if name in ("node", "bun", "npx", "uvx"):
        args = iter(words[1:])
        return next((w for w in args if w not in ("-y", "--yes", "--")), "")
    return words[0]


def _infrastructure(words):
    target = _entry(words)
    if os.path.isabs(target) and (target.endswith(".py") or os.path.basename(target) == "aem"):
        path = os.path.realpath(target)
        if path == _AEM or path.startswith(str(_PROGRAM) + os.sep):
            return True
    name = re.sub(r"\.(?:py|[cm]?js)$", "", os.path.basename(target))
    return os.path.basename(words[0]) == "caffeinate" or bool(_MCP.search(name))


def _work(root, children, processes):
    """Follow shell wrappers. A helper owns its branch, never a sibling command."""
    pending = [root]
    for pid in pending:
        words = processes[pid][1]
        if _infrastructure(words):
            continue
        if program(words) not in SHELLS or not children.get(pid):
            return program(words)
        pending.extend(p for p in children[pid] if p not in pending)
    return None


def commands(processes, seat, panes, birth=born):
    """{owner: [command]} for {owner: (pane, assistant or None)}. A command is a child of the session, with its subtree."""
    children = {}
    for pid, (parent, _) in processes.items():
        children.setdefault(parent, []).append(pid)
    nearest = {}
    for pid, (_, words) in processes.items():
        if not _is_assistant(words, ASSISTANTS):
            continue
        pane, steps = seat(str(pid))
        for owner, (wanted, agent) in panes.items():
            if pane == wanted and _is_assistant(words, (agent,) if agent else ASSISTANTS):
                if owner not in nearest or steps < nearest[owner][0]:
                    nearest[owner] = steps, pid
    out = {}
    for owner, (_, root) in nearest.items():
        session = birth(root)
        if not session:
            continue
        hosts, out[owner] = [root], []
        for host in hosts:
            for pid in children.get(host, ()):
                seen, words = birth(pid), processes[pid][1]
                if not seen:
                    continue
                if seen[1] - session[1] < STARTUP and _is_assistant(words, ASSISTANTS, launcher=True):
                    hosts.append(pid)
                    continue
                if name := _work(pid, children, processes):
                    out[owner].append(dict(key=seen[0], pid=pid, started=seen[1], program=name))
    return out
