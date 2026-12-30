"""Team context and fixed commands used during observation."""

import os
import subprocess

from agents.codex_startup import without_art
from domain.errors import ValidationError
from domain.values import FixedLine


def line(allowed, rename, team, program, folder, /, what, who):
    """Build a fixed member command with the current team paths."""
    if what not in allowed():
        raise ValueError(f"eng never types: {what}")
    name = team()["members"][who]["name"] if what == rename else ""
    return FixedLine(what, who, name=name, program=os.path.abspath(program()), folder=folder())


def describe_line(line, /, what, who):
    """A refusal or dry run must still be printable if the path cannot be typed."""
    try:
        return str(line(what, who))
    except ValidationError as error:
        return f"{what} ({error})"


def live_lead_panes(tmux, /, cfg, server):
    """Pane numbers are meaningful only on the pinned tmux server."""
    if not server:
        return set()
    try:
        listed = tmux(cfg, "list-panes", "-a", "-F", "#{pid} #{start_time} #{pane_id} #{pane_dead}")
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {fields[2] for row in (listed or "").splitlines() if len(fields := row.split()) == 4
            and fields[:2] == server and fields[3] == "0"}


def _lead_session(cfg, seen):
    members = set(cfg["members"]) | {m["name"] for m in cfg["members"].values()}
    return seen.get("session") and seen.get("name") not in members


def read_lead_context(live_lead_panes, codex_state, agy_state, claude, /, cfg, server, seat=None):
    pins = cfg["meta"].get("lead_panes", {})
    live = live_lead_panes(cfg, server) if pins else set()
    readings = {}
    for name, pane in pins.items():
        if pane not in live:
            continue
        # Older teams pin Codex panes without specifying an agent.
        configured = cfg["meta"].get("lead_agents", {}).get(name)
        agent = configured or "codex"
        if agent == "agy":
            seen = agy_state(cfg, pane)
        elif agent == "codex":
            seen = codex_state(cfg, pane)
            if not configured and seen["state"] == "unreadable" and seat:
                agent = "claude"
        if agent == "claude":
            seen = claude(pane, seat)
            if not seen or not _lead_session(cfg, seen):
                continue
        if seen.get("state") in ("idle", "busy", "waiting"):
            fields = ("state", "since", "model", "effort", "quota", "context_unknown")
            reading = {key: seen[key] for key in fields if seen.get(key) is not None}
            if seen.get("used"):  # Probes also use zero for missing token counts.
                reading["used"] = seen["used"]
            if agent == "codex" and seen.get("context_left") is not None:
                reading["context_left"] = seen["context_left"]
            readings[name] = dict(reading, pane=pane, agent=agent, configured=configured)
    return {"server": server, "panes": readings} if readings else {}


def visible_lead_context(live_lead_panes, /, cfg, server, observed, *, detailed=False):
    if not observed or observed["server"] != server:
        return {}
    live = live_lead_panes(cfg, server)
    pins = cfg["meta"].get("lead_panes", {})
    visible = {}
    for name, reading in observed["panes"].items():
        if pins.get(name) != reading["pane"] or reading["pane"] not in live:
            continue
        agent = cfg["meta"].get("lead_agents", {}).get(name)
        if "configured" in reading and agent != reading["configured"]:
            continue
        if agent and agent != reading.get("agent", "codex"):
            continue
        if detailed:
            visible[name] = {k: v for k, v in reading.items() if k not in ("pane", "configured")}
        elif reading.get("context_left") is not None:
            visible[name] = {"context_left": reading["context_left"]}
    return visible


def lead_agent(tmux, claude, agy, codex, started, /, cfg, name, pane, seat, server):
    """Observe a configured lead only while its pinned server and pane remain live."""
    agent = cfg["meta"].get("lead_agents", {}).get(name, "claude")
    if name not in cfg["meta"].get("lead", ()) or pane not in live_lead_panes(tmux, cfg, server):
        return None
    try:
        row = tmux(cfg, "display-message", "-p", "-t", pane,
                   "#{pane_pid} #{pane_dead} #{pane_current_command} #{pane_width}")
        parts = (row or "").split()
        if len(parts) not in (3, 4):
            return None
        pid, dead, command = parts[:3]
        width = int(parts[3]) if len(parts) == 4 else None
        birth = started(int(pid))
        if dead != "0" or not birth:
            return None
        if agent == "claude":
            seen = claude(pane, seat)
            if not _lead_session(cfg, seen):
                return None
            nonempty = bool(seen.get("used") or seen.get("asked"))
            identity = seen["session"]
        else:
            if agent == "agy" and os.path.basename(command) != "agy":
                return None
            seen = (agy if agent == "agy" else codex)(cfg, pane)
            screen = tmux(cfg, "capture-pane", "-p", "-t", pane) or ""
            if agent == "agy":
                rows = screen.splitlines()
                prompt = next((i for i in range(len(rows) - 1, -1, -1)
                               if rows[i].strip() in (">", "> ")), None)
                top = next((i for i in range((prompt or 0) - 1, -1, -1)
                            if rows[i].strip() and set(rows[i].strip()) == {"─"}), None)
                nonempty = bool(top is not None and any(row.strip() for row in rows[:top]))
            else:
                nonempty = not codex_empty(screen, width)
            identity = command
        return {"agent": agent, "pane": pane, "pin": [server, pane, pid, str(birth), identity],
                "state": seen.get("state"), "nonempty": nonempty, "asked": seen.get("asked"),
                "context_left": seen.get("context_left"), "used": seen.get("used"),
                "cache_ends": seen.get("cache_ends")}
    except (OSError, ValueError, TypeError, IndexError, subprocess.TimeoutExpired):
        return None


def codex_empty(screen, width=None):
    """Recognize the blank composer and its standard startup box, not a token estimate."""
    rows = screen.splitlines()
    prompt = next((i for i in range(len(rows) - 1, -1, -1)
                   if rows[i].strip() in ("›", "› Ask Codex to do anything")), None)
    if prompt is None:
        return False
    prefix = without_art(rows[:prompt], width)
    if prefix is None:
        return False
    header = [item for row in prefix if (item := row.strip(" ╭╮╰╯│─"))]
    if not header:
        return True
    if not header[0].startswith(">_ "):
        return False
    old = all(row.lower().startswith(("model:", "directory:")) for row in header[1:])
    new = (len(header) == 3 and (header[1] == "~" or header[1].startswith(("~/", "/")))
           and header[2].lower() == "local  ⌃x b cycle")
    return old or new
