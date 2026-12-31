"""Team context and fixed commands used during observation."""

import os
import subprocess

from agents.adapters import ProbeIO, adapter, codex_empty
from agents.terminal_observe import live_panes as live_lead_panes, target
from domain.assistants import LEGACY_PERCENT, profile
from domain.errors import ValidationError
from domain.values import FixedLine


EXACT = ("context_window_size", "context_used_tokens", "context_input_tokens", "context_output_tokens")


def line(allowed, rename, team, program, folder, /, what, who):
    """Build a fixed member command with the current team paths."""
    if what not in allowed():
        raise ValueError(f"AEM never types: {what}")
    name = team()["members"][who]["name"] if what == rename else ""
    return FixedLine(what, who, name=name, program=os.path.abspath(program()), folder=folder())


def describe_line(line, /, what, who):
    """A refusal or dry run must still be printable if the path cannot be typed."""
    try:
        return str(line(what, who))
    except ValidationError as error:
        return f"{what} ({error})"


def display_reading(seen):
    """Use hook activity in status views while retaining native state for delivery."""
    if seen and seen.get("state") in ("unknown", "idle", "busy") and seen.get("hook_state"):
        return {**seen, "state": seen["hook_state"], "since": seen["hook_since"]}
    return seen


def read_lead_context(live_lead_panes, io, /, cfg, server, seat=None):
    pins = cfg["meta"].get("lead_panes", {})
    live = live_lead_panes(cfg, server) if pins else set()
    readings = {}
    for name, pane in pins.items():
        if pane not in live:
            continue
        configured = cfg["meta"].get("lead_agents", {}).get(name)
        try:
            # Older teams pin Codex panes without specifying an agent.
            selected = adapter(LEGACY_PERCENT if configured is None else configured)
            seen = selected.lead_context(io, cfg, pane, seat)
            if configured is None and seen["state"] == "unreadable" and seat:
                selected = adapter()
                seen = selected.lead_context(io, cfg, pane, seat)
        except Exception:  # A failed probe must not hide the other leads.
            continue
        seen = display_reading(seen)
        state = seen.get("state") if seen else None
        if state in ("idle", "busy", "waiting") or (state == "shell" and not selected.profile.external):
            fields = ("state", "since", "model", "effort", "quota", "agy_quota", "context_unknown", "context_left", *EXACT)
            reading = {key: seen[key] for key in fields if seen.get(key) is not None}
            if seen.get("used"):  # Probes also use zero for missing token counts.
                reading["used"] = seen["used"]
            readings[name] = dict(reading, pane=pane, agent=selected.profile.name, configured=configured)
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
        if agent and agent != reading.get("agent", LEGACY_PERCENT):
            continue
        if detailed or (agent and profile(agent).token_adapter):
            visible[name] = {k: v for k, v in reading.items() if k not in ("pane", "configured")}
            continue
        keys = ("context_left", *EXACT)
        if reading.get("state") == "shell":
            keys += ("state", "model", "effort", "used", "context_unknown")
        elif reading.get("agent") == adapter().profile.name and reading.get("model"):
            keys += ("model", "effort")
        if shown := {key: reading[key] for key in keys if reading.get(key) is not None}:
            visible[name] = shown
    return visible


def lead_agent(terminal, claude, agy, codex, started, /, cfg, name, pane, seat, server):
    """Observe a configured lead only while its pinned server and pane remain live."""
    configured = cfg["meta"].get("lead_agents", {}).get(name)
    if name not in cfg["meta"].get("lead", ()) or pane not in live_lead_panes(terminal, cfg, server):
        return None
    try:
        selected = adapter(configured)
        found = target(terminal, cfg, pane)
        birth = found and started(int(found[0]))
        if not birth:
            return None
        pid, command, width = found
        io = ProbeIO.with_pane_probes(terminal, claude, agy, codex)
        observed = selected.lead(io, cfg, pane, seat, command, width)
        if observed is None:
            return None
        seen, nonempty, identity = observed
        pin = [server, pane, pid, str(birth)]
        if path := seen.get("_continuation"):
            pin.append(path)
        return {"agent": selected.profile.name, "pane": pane, "pin": [*pin, identity], "_continuation": path,
                "state": seen.get("state"), "session": seen.get("session"), "nonempty": nonempty, "asked": seen.get("asked"),
                "context_left": seen.get("context_left") if selected.profile.percent else None, "used": seen.get("used"),
                "cache_ends": seen.get("cache_ends"), "message_channel": seen.get("message_channel"),
                **{k: seen[k] for k in ("_model_identity", "context_used_tokens", "context_input_tokens", "lead_checkpoint_prompt",
                                        "draft", "dialog", "hook_state", "user_prompt", "background",
                                        "reset_turn", "reset_blank", "session_started_at", "_codex_start") if k in seen}}
    except (OSError, ValueError, TypeError, IndexError, subprocess.TimeoutExpired):
        return None
