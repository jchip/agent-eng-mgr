"""Trusted observation adapters for team members and leads."""

import os
from dataclasses import dataclass, field
from typing import Callable, Mapping, Optional

from agents.agy import _agy_merge, _agy_nonempty, agy_state
from agents.codex import codex_empty, codex_state
from domain.assistants import PROFILES, Profile, profile
from domain.errors import ValidationError


@dataclass(frozen=True)
class ProbeIO:
    tmux: Callable
    session: Callable
    pane_probes: Mapping[str, Callable] = field(default_factory=dict)

    @classmethod
    def with_pane_probes(cls, tmux, session, agy, codex):
        """Keep callers that pass their own built-in pane probes working."""
        return cls(tmux, session, {"agy": agy, "codex": codex})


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
