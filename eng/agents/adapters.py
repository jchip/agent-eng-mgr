"""Trusted observation adapters for team members and leads."""

import os
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Mapping, Optional

from agents import agy, codex
from agents.codex_startup import without_art
from domain.assistants import PROFILES, Profile, profile
from domain.errors import ValidationError


def agy_state(tmux, /, cfg, pane):
    """Observe only a live foreground agy in the selected pane."""
    if not pane:
        return dict(state="gone")
    try:
        where = tmux(cfg, "display-message", "-p", "-t", pane,
                     "#{cursor_y} #{cursor_x} #{pane_in_mode} #{pane_dead} #{pane_current_command}")
        if not where:
            return dict(state="gone")
        y, x, mode, dead, command = where.split()
        if int(dead):
            return dict(state="gone")
        if int(mode) or os.path.basename(command) != PROFILES["agy"].foreground:
            return dict(state="unreadable")
        text = tmux(cfg, "capture-pane", "-p", "-t", pane)
        return agy.observe(text, int(y), int(x), int(mode))
    except (ImportError, ValueError, OSError, subprocess.TimeoutExpired):
        return dict(state="unreadable")


def codex_state(tmux, /, cfg, pane):
    """Read the marked pane on this team's server. Never infer tokens or quota from a percentage."""
    if not pane:
        return dict(state="gone")
    try:
        where = tmux(cfg, "display-message", "-p", "-t", pane, "#{cursor_y} #{cursor_x} #{pane_in_mode} #{pane_dead}")
        if not where:
            return dict(state="gone")
        y, x, mode, dead = map(int, where.split())
        if dead:
            return dict(state="gone")
        text = tmux(cfg, "capture-pane", "-p", "-t", pane)
        return codex.observe(text, y, x, mode)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return dict(state="unreadable")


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


def _agy_nonempty(screen, _width):
    rows = screen.splitlines()
    prompt = next((i for i in range(len(rows) - 1, -1, -1)
                   if rows[i].strip() in (">", "> ")), None)
    top = next((i for i in range((prompt or 0) - 1, -1, -1)
                if rows[i].strip() and set(rows[i].strip()) == {"─"}), None)
    return bool(top is not None and any(row.strip() for row in rows[:top]))


def _agy_merge(seen, observed):
    if seen["state"] == "idle" and observed["state"] != "idle":
        seen["state"] = observed["state"]
    if seen.get("model") and seen["model"] != observed.get("model"):
        return seen  # The footer's effort belongs to a different model.
    return {**seen, **{k: observed[k] for k in ("model", "effort") if k in observed}}


@dataclass(frozen=True)
class ProbeIO:
    tmux: Callable
    session: Callable
    pane_probes: Mapping[str, Callable] = field(default_factory=dict)


@dataclass(frozen=True)
class Adapter:
    profile: Profile
    probe: Optional[Callable] = None
    screen_nonempty: Optional[Callable] = None
    merge_state: Optional[Callable] = None

    def observe(self, io, cfg, pane, seat):
        if self.probe is None:
            return io.session(pane, seat)
        if override := io.pane_probes.get(self.profile.name):
            return override(cfg, pane)
        return self.probe(io.tmux, cfg, pane)

    def member(self, io, team, asked, m, seat):
        pane = m.get("pane")
        if state := m.get("state"):
            seen = asked(state)
            if self.merge_state is None:
                return seen
        else:
            seen = None
        if self.probe is None:
            return self.observe(io, None, pane, seat) if pane else None
        observed = self.observe(io, team(), pane, seat)
        if seen is not None:
            return self.merge_state(seen, observed)
        return {"since": None, "used": 0, **observed}

    def lead_context(self, io, cfg, pane, seat):
        seen = self.observe(io, cfg, pane, seat)
        if self.probe is None and seen:
            members = set(cfg["members"]) | {m["name"] for m in cfg["members"].values()}
            if not seen.get("session") or seen.get("name") in members:
                return None
        return seen

    def lead(self, io, cfg, pane, seat, command, width):
        if self.profile.foreground and os.path.basename(command) != self.profile.foreground:
            return None
        seen = self.lead_context(io, cfg, pane, seat)
        if not seen:
            return None
        if self.probe is None:
            return seen, bool(seen.get("used") or seen.get("asked")), seen["session"]
        screen = io.tmux(cfg, "capture-pane", "-p", "-t", pane) or ""
        return seen, self.screen_nonempty(screen, width), command


ADAPTERS = {
    "claude": Adapter(PROFILES["claude"]),
    "codex": Adapter(PROFILES["codex"], codex_state, lambda screen, width: not codex_empty(screen, width)),
    "agy": Adapter(PROFILES["agy"], agy_state, _agy_nonempty, _agy_merge),
}


def adapter(name=None):
    selected = profile(name)
    if selected.name not in ADAPTERS:
        raise ValidationError(f"no observation adapter for assistant: {selected.name}")
    return ADAPTERS[selected.name]
