"""The first phase of a round: what the database said before, and what the team looks like now."""

import time
from dataclasses import dataclass
from typing import Callable, Optional

from agents.terminal_observe import name as terminal_name
from domain.assistants import member as assistant
from store.state import SERVER_PIN, value
from . import log_wait, model_roles
from .progress import completed
from .team_observation import display_reading


@dataclass(frozen=True)
class Baseline:
    """What the database said before the slow reads. A change since then makes a reading stale."""
    untils: dict
    server: object
    model_epochs: dict
    replaced: dict
    sessions: dict

    @classmethod
    def read(cls, db):
        return cls({k: dict(u) for k, u in (value(db, "untils") or {}).items() if not u.get("ended")},
                   value(db, SERVER_PIN), value(db, "claude_model_epochs") or {}, value(db, "replaced") or {},
                   cls.identities(db))

    @staticmethod
    def identities(db):
        return {who: (state.get("session"), state.get("pin")) for who, state in (value(db, "states") or {}).items()}


@dataclass(frozen=True)
class RoundStart:
    configured: dict
    mode: object
    baseline: Baseline
    placement: tuple
    machines: dict
    checks: tuple


@dataclass(frozen=True)
class Observation:
    """Everything one round saw outside the lock. cfg is configured with the panes found now."""
    configured: dict
    baseline: Baseline
    cfg: dict
    seat: object
    states: dict
    server: object
    lead_context: dict
    now: float
    timers: dict
    waits: dict
    agy_models: Optional[dict] = None
    processes: Optional[dict] = None
    queues: Optional[list] = None


@dataclass(frozen=True)
class Observer:
    """Reads panes, sessions, timers and logs. It is slow, so it never holds the lock."""
    server: Callable
    seats: Callable
    numbered: Callable
    placed: Callable
    look: Callable
    lead_context: Callable
    timer: Callable
    agy_model: Optional[Callable] = None
    processes: Optional[Callable] = None
    observe_member: Optional[Callable] = None
    queues: Optional[Callable] = None

    def observe(self, configured, baseline, placement=None):
        pinned = any(self.numbered(m) or _needs_pin(m) for m in configured["members"].values())
        server = self.server(configured) if pinned else None
        completed()
        cfg = self.placed(configured, placement)
        seat = self.seats(cfg)
        completed()
        states = self._states(cfg, seat, not baseline.server or server != baseline.server)
        read_models = self.agy_model and server and server == baseline.server
        agy_models = model_roles.read_agy(self.agy_model, cfg, server) if read_models else {}
        lead_context = self.lead_context(configured, baseline.server, seat)
        completed()
        now = time.time()
        processes = self.processes(cfg, seat, states, now) if self.processes else None
        timers = {who: self.timer(cfg, m, states.get(who, {}), now) for who, m in cfg["members"].items()}
        waits = log_wait.observe(baseline.untils, now)
        queues = self.queues(cfg) if self.queues else None
        return Observation(configured, baseline, cfg, seat, states, server, lead_context, now, timers, waits, agy_models, processes, queues)

    def _states(self, cfg, seat, unpinned):
        lost = {who: dict(state="gone", since=None, used=0, why=why) for who, why in cfg["lost"].items()}
        for who, member in cfg["members"].items():
            if unpinned and _needs_pin(member):
                lost[who] = dict(state="gone", since=None, used=0, why=f"{terminal_name(cfg)} server is not pinned")
        states = {}
        for who, m in cfg["members"].items():
            if s := lost.get(who) or (self.observe_member(who, m, seat) if self.observe_member else self.look(m, seat)):
                states[who] = display_reading(dict(s))
            completed()
        for who, s in states.items():
            if assistant(cfg["members"][who]).external:
                s["agent"] = cfg["members"][who]["agent"]
        return states


def _needs_pin(member):
    return "remote" not in member and assistant(member).external and assistant(member).numbered
