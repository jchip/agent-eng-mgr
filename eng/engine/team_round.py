"""Observe a team, commit one set of round decisions, and dispatch them."""

import time
from dataclasses import dataclass

from domain.assistants import member as assistant
from domain.notice import notice
from domain.team import called
from plugins import machine as machine_plugins
from store.state import value
from . import session_activity


@dataclass
class Observation:
    cfg: dict
    seat: object
    states: dict
    server: object


def one_round(team, data, folder, read_lead_context, scan_tracked, observe, read_timers, check_projects, apply_observations,
              apply_checks, decide, deliver, wake_lead, log_round):
    configured = team()
    with data() as db:
        if value(db, "mode") == "off":
            return value(db, "beat", time.time())
        active_untils = {k: dict(u) for k, u in (value(db, "untils") or {}).items() if not u.get("ended")}
        lead_server = value(db, "tmux")
        model_epochs = value(db, "claude_model_epochs") or {}
    observation = observe(configured, lead_server)
    lead_context = read_lead_context(configured, lead_server, observation.seat)
    cfg, states = observation.cfg, observation.states
    now = time.time()
    readings = read_timers(observation, now)
    scanned = scan_waits(scan_tracked, active_untils)
    plugin_saved, plugin_results = collect_plugins(data, folder, cfg, now)
    check_results = check_projects(data, cfg, states, now)
    with data() as db:
        apply_observations(db, observation, configured, model_epochs, readings, lead_context, scanned, now)
        check_notices = apply_checks(db, cfg, check_results, now)
        apply_plugins(team, db, cfg, plugin_saved, plugin_results, now)
        restarted, acts_found, decision, out = decide(db, observation, check_notices, now)
    typed = deliver(cfg, states, observation.seat, restarted, acts_found, now)
    wake_lead(cfg, observation.seat, now)
    with data() as db:
        log_round(db, cfg, states, typed, decision, out, now)


def observe(server, numbered, placed, seats, look, /, cfg, lead_server):
    srv = server(cfg) if any(numbered(m) or (assistant(m).external and assistant(m).numbered) for m in cfg["members"].values()) else None
    cfg = placed(cfg)
    seat = seats(cfg)
    lost = {who: dict(state="gone", since=None, used=0, why=why) for who, why in cfg["lost"].items()}
    for who, member in cfg["members"].items():
        if assistant(member).external and assistant(member).numbered and (not lead_server or srv != lead_server):
            lost[who] = dict(state="gone", since=None, used=0, why="tmux server is not pinned")
    states = {who: dict(s) for who, m in cfg["members"].items() if (s := lost.get(who) or look(m, seat))}     # slow, so outside of the lock
    for who, s in states.items():
        if assistant(cfg["members"][who]).external:
            s["agent"] = cfg["members"][who]["agent"]
    return Observation(cfg, seat, states, srv)


def read_timers(read_timer, /, observation, now):
    cfg, states = observation.cfg, observation.states
    return {who: read_timer(cfg, m, states.get(who, {}), now) for who, m in cfg["members"].items()}


def scan_waits(scan_tracked, active_untils):
    return {key: (wait["id"], wait["pos"], wait.get("anchor"),
                  *scan_tracked(wait["file"], wait["pos"], wait["matches"], wait.get("anchor")))
            for key, wait in active_untils.items()}


def collect_plugins(data, folder, cfg, now):
    if not cfg.get("machine_plugins"):
        return {}, []
    with data() as db:
        saved = value(db, "machine_plugins") or {}
    return saved, machine_plugins.collect(folder(), cfg, saved, now)


def check_projects(due_checks, check_input, run_checks, /, data, cfg, states, now):
    checks = cfg.get("checks", [])
    check_results = []
    if checks:
        with data() as db:
            due = due_checks(checks, value(db, "checks") or {}, now)
            payload = check_input(db, cfg, states, now) if due else None
        if due:
            check_results = run_checks(due, payload)
    return check_results


def apply_observations(team, dead, model_config, retain_models, end_wait_at, settle, record_timers,
                       observe_clear_contexts, apply_untils, /, db, observation, configured, model_epochs,
                       readings, lead_context, scanned, now):
    states = observation.states
    if not 0 <= now - (value(db, "beat") or now) <= dead:
        value(db, "awake", now)
    before = value(db, "states") or {}
    apply_models(team, model_config, retain_models, db, states, configured, model_epochs)
    apply_busy_transitions(end_wait_at, settle, db, states, before, now, configured["members"])
    observe_clear_contexts(db, states)
    session_activity.observe(db, states, now)
    value(db, "states", record_timers(states, before, readings, now))
    value(db, "lead_context", lead_context)
    apply_untils(db, scanned, now)


def apply_models(team, model_config, retain_models, db, states, configured, model_epochs):
    models = value(db, "claude_models") or {}
    current_members = team()["members"]
    current_epochs = value(db, "claude_model_epochs") or {}
    for who, state in states.items():
        if (model_config(configured["members"].get(who)) != model_config(current_members.get(who))
                or model_epochs.get(who, 0) != current_epochs.get(who, 0)):
            state.pop("model", None)
            state.pop("effort", None)
            state.pop("_model_identity", None)
    saved_models = retain_models({"members": current_members}, states, models)
    if saved_models != models:
        value(db, "claude_models", saved_models)


def apply_busy_transitions(end_wait_at, settle, db, states, before, now, members):
    busy_after = dict(value(db, "busy_after_idle") or {})
    ew_seen = dict(value(db, "end_wait_busy") or {})
    busy_changed = ew_changed = False
    for who, s in states.items():
        old = before.get(who, {})
        managed = members.get(who, {}).get("manage_context")
        if s["since"] is None:
            same = old.get("state") == s["state"] and (not managed or old.get("session") == s.get("session"))
            s["since"] = old["since"] if same else now
            if managed and s["state"] == "idle":
                s["idle_since_estimated"] = old.get("idle_since_estimated", True) if same else old.get("state") != "busy"
        if s["state"] == "busy" and (old.get("state") in ("idle", "shell") or (managed and old.get("state") != "busy")):
            ew_at = end_wait_at(db, who, max(ew_seen.get(who, 0), now - settle))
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


def apply_plugins(team, db, cfg, plugin_saved, plugin_results, now):
    if cfg.get("machine_plugins") or plugin_saved:
        current = {p["name"]: p for p in team().get("machine_plugins", [])}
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


def decide(team, log, numbered, needs_pane, judge, of_jams, collect_batch, checkin, keep, /,
           db, observation, check_notices, now):
    cfg, states, seat, srv = observation.cfg, observation.states, observation.seat, observation.server
    fok = sorted(i for i, m in cfg["members"].items() if "free_ok" in m)
    if fok != (value(db, "warned_free_ok") or []):
        value(db, "warned_free_ok", fok)
        if fok:
            log(now, f"WARNING: free_ok ({', '.join(fok)}) is removed and has no effect; use eng idle-ok")
    want = value(db, "tmux")
    by_number = {i for i in cfg["numbered"] if numbered(cfg["members"][i]) or needs_pane(team()["members"].get(i, {}))}
    restarted = by_number if want and srv and srv != want else set()
    value(db, "had_env", sorted({*(value(db, "had_env") or []), *cfg["env"]}))
    pins = value(db, "pins") or {}
    left = {i: p for i, p in pins.items() if i in cfg["members"] and states.get(i, {}).get("name") != cfg["members"][i]["name"]}
    if left != pins:
        value(db, "pins", left)
    found = judge(db, cfg, states, now) + of_jams(db, cfg, states, seat, now) + check_notices
    if restarted:
        found.append(notice("NOW", f"tmux {srv[0]} {srv[1]}", None, None,
                            f"tmux restarted, the panes of {', '.join(called(cfg, i) for i in sorted(restarted))} may have changed. "
                            "Confirm them: eng config or eng team apply", "lead"))
    acts_found = collect_batch(db, found, now)
    out, decision = checkin(db, cfg, states, now)
    keep(db, acts_found + ([out] if out else []), now)
    value(db, "beat", now)
    return restarted, acts_found, decision, out
