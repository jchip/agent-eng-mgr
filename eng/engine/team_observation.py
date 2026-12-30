"""Team context and fixed commands used during observation."""

import os
import subprocess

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


def read_lead_context(live_lead_panes, codex_state, /, cfg, server):
    pins = cfg["meta"].get("lead_panes", {})
    live = live_lead_panes(cfg, server) if pins else set()
    readings = {}
    for name, pane in pins.items():
        if pane in live:
            seen = codex_state(cfg, pane)
            if seen["state"] in ("idle", "busy", "waiting") and (left := seen.get("context_left")) is not None:
                readings[name] = {"pane": pane, "context_left": left}
    return {"server": server, "panes": readings} if readings else {}


def visible_lead_context(live_lead_panes, /, cfg, server, observed):
    if not observed or observed["server"] != server:
        return {}
    live = live_lead_panes(cfg, server)
    pins = cfg["meta"].get("lead_panes", {})
    return {name: {"context_left": reading["context_left"]} for name, reading in observed["panes"].items()
            if pins.get(name) == reading["pane"] and reading["pane"] in live}
