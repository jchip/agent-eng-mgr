"""Observe a team, commit one set of round decisions, and dispatch them."""

import time
from dataclasses import dataclass
from typing import Callable, Optional

from agents.terminal_observe import name as terminal_name
from domain.assistants import member as assistant
from domain.notice import notice
from domain.team import called
from plugins import machine as machine_plugins
from store.state import SERVER_PIN, value
from . import embedded_runtime, log_wait, model_roles, session_activity
from .team_observation import display_reading
from .delivery import update_handout_key
from .member_context import _end_wait_at, observe_clear_contexts
from .model_cache import model_config, retain_models
from .progress import completed
from .round_delivery import Dispatcher
from .round_support import record_quota, record_timers

@dataclass(frozen=True)
class Baseline:
    """What the database said before the slow reads. A change since then makes a reading stale."""
    untils: dict
    server: object
    model_epochs: dict
    replaced: dict

    @classmethod
    def read(cls, db):
        return cls({k: dict(u) for k, u in (value(db, "untils") or {}).items() if not u.get("ended")},
                   value(db, SERVER_PIN), value(db, "claude_model_epochs") or {}, value(db, "replaced") or {})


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


@dataclass(frozen=True)
class Plan:
    """What the round decided. Members in restarted get nothing until their panes are confirmed."""
    restarted: set
    actions: list
    decision: object
    checkin: Optional[dict]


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

    def observe(self, configured, baseline):
        pinned = any(self.numbered(m) or _needs_pin(m) for m in configured["members"].values())
        server = self.server(configured) if pinned else None
        cfg = self.placed(configured)
        seat = self.seats(cfg)
        states = self._states(cfg, seat, not baseline.server or server != baseline.server)
        read_models = self.agy_model and server and server == baseline.server
        agy_models = model_roles.read_agy(self.agy_model, cfg, server) if read_models else {}
        lead_context = self.lead_context(configured, baseline.server, seat)
        now = time.time()
        processes = self.processes(cfg, seat, states, now) if self.processes else None
        timers = {who: self.timer(cfg, m, states.get(who, {}), now) for who, m in cfg["members"].items()}
        waits = log_wait.observe(baseline.untils, now)
        return Observation(configured, baseline, cfg, seat, states, server, lead_context, now, timers, waits, agy_models, processes)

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
    return assistant(member).external and assistant(member).numbered


@dataclass(frozen=True)
class Recorder:
    """Stores an observation. What changed while it was made is not overwritten."""
    team: Callable
    dead_after: int
    settle: int

    def record(self, db, seen):
        embedded_runtime.observed(db, seen.now)
        states, now = seen.states, seen.now
        replaced = value(db, "replaced") or {}
        for who in [w for w in states if seen.baseline.replaced.get(w) != replaced.get(w)]:
            del states[who]     # it was the session before
        if not 0 <= now - (value(db, "beat") or now) <= self.dead_after:
            value(db, "awake", now)
        before = value(db, "states") or {}
        current = self.team()
        identities = self._models(db, seen, current)
        seen, updated = model_roles.refresh(db, seen, current, identities)
        self._busy_transitions(db, seen, before)
        observe_clear_contexts(db, states)
        session_activity.observe(db, states, now)
        record_quota(db, seen, current, states, before, replaced)
        value(db, "states", record_timers(states, before, seen.timers, now))
        value(db, "lead_context", seen.lead_context)
        log_wait.apply(db, seen.waits, now)
        return seen, updated

    def _models(self, db, seen, cfg):
        models = value(db, "claude_models") or {}
        members, current = seen.configured["members"], cfg["members"]
        epochs = value(db, "claude_model_epochs") or {}
        for who, state in seen.states.items():
            if (model_config(members.get(who)) != model_config(current.get(who))
                    or seen.baseline.model_epochs.get(who, 0) != epochs.get(who, 0)):
                for key in ("model", "model_source", "effort", "_model_identity"):
                    state.pop(key, None)
        identities = {who: state["_model_identity"] for who, state in seen.states.items() if state.get("_model_identity")}
        saved = retain_models(model_config, {"members": current}, seen.states, models)
        if saved != models:
            value(db, "claude_models", saved)
        return identities

    def _busy_transitions(self, db, seen, before):
        now, members = seen.now, seen.configured["members"]
        busy_after = dict(value(db, "busy_after_idle") or {})
        ew_seen = dict(value(db, "end_wait_busy") or {})
        busy_changed = ew_changed = False
        for who, s in seen.states.items():
            old = before.get(who, {})
            managed = members.get(who, {}).get("manage_context")
            if s["since"] is None:
                same = (old.get("state") == s["state"] and old.get("dialog") == s.get("dialog")
                        and old.get("draft") == s.get("draft")
                        and (not managed or old.get("session") == s.get("session")))
                s["since"] = old["since"] if same else now
                if managed and s["state"] == "idle":
                    s["idle_since_estimated"] = old.get("idle_since_estimated", True) if same else old.get("state") != "busy"
            if s["state"] == "busy" and (old.get("state") in ("idle", "shell") or (managed and old.get("state") != "busy")):
                ew_at = _end_wait_at(db, who, max(ew_seen.get(who, 0), now - self.settle))
                if ew_at and ew_at > ew_seen.get(who, 0):
                    ew_seen[who] = ew_at
                    ew_changed = True
                else:
                    busy_after[who] = now
                    busy_changed = True
        if busy_changed:
            value(db, "busy_after_idle", busy_after)
        if ew_changed:
            value(db, "end_wait_busy", ew_seen)


@dataclass(frozen=True)
class ProjectChecks:
    """The project's own checks: due ones run outside the lock."""
    data: Callable
    due: Callable
    payload: Callable
    run: Callable
    notices: Callable

    def collect(self, seen):
        checks = seen.cfg.get("checks", [])
        if not checks:
            return []
        with self.data() as db:
            due = self.due(checks, value(db, "checks") or {}, seen.now)
            payload = self.payload(db, seen.cfg, seen.states, seen.now) if due else None
        return self.run(due, payload) if due else []

    def apply(self, db, seen, results):
        return self.notices(db, seen.cfg, results, seen.now)


@dataclass(frozen=True)
class MachinePlugins:
    """Machine inventories: read outside the lock, kept only for plugins that are still configured the same."""
    data: Callable
    team: Callable
    folder: Callable

    def collect(self, seen):
        if not seen.cfg.get("machine_plugins"):
            return {}, []
        with self.data() as db:
            saved = value(db, "machine_plugins") or {}
        return saved, machine_plugins.collect(self.folder(), seen.cfg, saved, seen.now)

    def apply(self, db, seen, collected):
        (plugin_saved, plugin_results), cfg, now = collected, seen.cfg, seen.now
        if cfg.get("machine_plugins") or plugin_saved:
            current = {p["name"]: p for p in self.team().get("machine_plugins", [])}
            configured = {name for name, p in current.items() if p.get("enabled", False)}
            before_plugins = value(db, "machine_plugins") or {}
            saved = {name: item for name, item in before_plugins.items() if name in current}
            original = {p["name"]: p for p in cfg.get("machine_plugins", [])}
            for name, result in plugin_results:
                if name not in configured or current[name] != original[name]:
                    continue
                old = saved.get(name, {})
                summary = f"{len(result['machines'])} machines" if result["ok"] else result["error"]
                history = old.get("history", [])[-4:] + [dict(at=now, ok=result["ok"], summary=summary)]
                saved[name] = dict(last_run=now, ok=result["ok"], ok_at=now if result["ok"] else old.get("ok_at"),
                                   err_seq=None if result["ok"] else 1, history=history,
                                   machines=result.get("machines", []), observed_at=result.get("observed_at"), config=current[name])
            if saved != before_plugins:
                value(db, "machine_plugins", saved)


@dataclass(frozen=True)
class PaneWatch:
    """Finds the members whose pane number says nothing any more, because the terminal restarted."""
    team: Callable
    numbered: Callable
    needs_pane: Callable

    def restarted(self, db, seen):
        cfg, states = seen.cfg, seen.states
        want = value(db, SERVER_PIN)
        by_number = {i for i in cfg["numbered"] if self.numbered(cfg["members"][i]) or self.needs_pane(self.team()["members"].get(i, {}))}
        value(db, "had_env", sorted({*(value(db, "had_env") or []), *cfg["env"]}))
        pins = value(db, "pins") or {}
        left = {i: p for i, p in pins.items() if i in cfg["members"] and states.get(i, {}).get("name") != cfg["members"][i]["name"]}
        if left != pins:
            value(db, "pins", left)
        return by_number if want and seen.server and seen.server != want else set()

    @staticmethod
    def notices(seen, restarted):
        if not restarted:
            return []
        names = ", ".join(called(seen.cfg, i) for i in sorted(restarted))
        return [notice("NOW", f"{terminal_name(seen.cfg)} {seen.server[0]} {seen.server[1]}", None, None,
                       f"{terminal_name(seen.cfg)} restarted, the panes of {names} may have changed. "
                       "Confirm them: aem config or aem team apply", "lead")]


@dataclass(frozen=True)
class Rules:
    """What the members and the lead should get for an observation."""
    judge: Callable
    jams: Callable
    batch: Callable
    checkin: Callable


@dataclass(frozen=True)
class Planner:
    """Turns an observation into stored notices and the actions of this round."""
    panes: PaneWatch
    rules: Rules
    keep: Callable
    log: Callable
    processes: Optional[Callable] = None

    def plan(self, db, seen, check_notices):
        cfg, states, now, rules = seen.cfg, seen.states, seen.now, self.rules
        self._warn_free_ok(db, cfg, now)
        restarted = self.panes.restarted(db, seen)
        value(db, "beat", now)  # Eligibility uses the observations recorded in this transaction.
        found = rules.judge(db, cfg, states, now) + rules.jams(db, cfg, states, seen.seat, now) + check_notices
        if self.processes:
            found += self.processes(db, cfg, seen.processes, now)
        model_warnings = model_roles.agy_notices(db, seen, self.panes.team())
        actions = rules.batch(db, found + self.panes.notices(seen, restarted) + model_roles.unknown_notices(cfg), now)
        for n in actions:
            update_handout_key(db, n)
        checkin, decision = rules.checkin(db, cfg, states, now)
        self.keep(db, actions + model_warnings + ([checkin] if checkin else []), now)
        return Plan(restarted, actions, decision, checkin)

    def _warn_free_ok(self, db, cfg, now):
        old = sorted(i for i, m in cfg["members"].items() if "free_ok" in m)
        if old != (value(db, "warned_free_ok") or []):
            value(db, "warned_free_ok", old)
            if old:
                self.log(now, f"WARNING: free_ok ({', '.join(old)}) is removed and has no effect; use aem idle-ok")


@dataclass(frozen=True)
class Round:
    """One round: read without the lock, decide in one transaction, deliver, then log."""
    data: Callable
    team: Callable
    write: Callable
    observer: Observer
    plugins: MachinePlugins
    checks: ProjectChecks
    recorder: Recorder
    planner: Planner
    dispatcher: Dispatcher
    wake_lead: Callable
    log: Callable

    def run(self):
        configured = self.team()
        with self.data() as db:
            if value(db, "mode") == "off":
                return value(db, "beat", time.time())
            baseline = Baseline.read(db)
        seen = self.observer.observe(configured, baseline)
        completed()
        machines = self.plugins.collect(seen)
        completed()
        results = self.checks.collect(seen)
        completed()
        with self.data() as db:
            seen, updated = self.recorder.record(db, seen)
            check_notices = self.checks.apply(db, seen, results)
            self.plugins.apply(db, seen, machines)
            plan = self.planner.plan(db, seen, check_notices)
            if updated is not None:
                self.write(updated)
        typed = self.dispatcher.dispatch(seen, plan)
        completed()
        self.wake_lead(seen.cfg, seen.seat, seen.now)
        with self.data() as db:
            self.log(db, seen.cfg, seen.states, typed, plan.decision, plan.checkin, seen.now)
