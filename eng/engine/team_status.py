"""Read task, member, machine and lead status using a caller-selected database source."""

import time

from domain.model_roles import effective_model, model_rank
from domain.task import review_status
from domain.team import called
from plugins import machine as machine_plugins
from store import assignment, loop_notices, tasks as task_store
from store.machines import MachineRepo
from store.queue import running
from store.state import SERVER_PIN, read
from . import embedded_runtime, remote_hub, task_activity, undelivered, wait_compact
from .team_observation import display_reading


def status(team, data, task_rows, dead, member_rows, machine_details, lead_status, visible_lead_context, shown, cache_advice, /, source=None):
    """Build the status data for the CLI or an observer with a read-only source."""
    with (source or data)() as db:
        cfg = team()
        of_loop = {key: item for key in ("mode", "beat", "states", "reservations", SERVER_PIN, "lead_context", "shuffled", "machine_plugins")
                   if (item := read(db, key)) is not None}
        tasks = task_rows(db, cfg, of_loop.get("states"), of_loop.get("reservations") or {})
        repo = MachineRepo(db)
        leases = repo.leases()
        use = {name: lease.holder(repo.team) for name, lease in leases.items()}
        warnings = dead(db)
        now = time.time()
        idle_ok_map, rest, seen, activity = member_rows(db, cfg, of_loop, now)
        busy, observations, plugins_enabled, held = machine_details(db, cfg, of_loop, now)
        remote = remote_hub.status(db, cfg["remotes"], now) if cfg.get("remotes") else {}
        local = embedded_runtime.snapshot(db, cfg, seen, now)
        lw_status = lead_status(db, now)
        gap = loop_notices.latest_round_gap(db)
        ended = task_store.ended_counts(db)
        mode = of_loop.get("mode", "dry")
        waiting = undelivered.rows(db, cfg)
        risks = {w: {**risk, "message": risk["message"] + cache_advice(db, cfg, w, s, now, risk["risk"])} for w, s in seen.items()
                 if mode != "off" and not warnings and (risk := wait_compact.cache_risk(db, cfg, w, s, now)[0])}
    has = {w: [t["id"] for t in tasks if t["state"] == "RUNNING" and t["member"] == w] for w in cfg["members"]}
    lead_context = (visible_lead_context(cfg, of_loop.get(SERVER_PIN), of_loop.get("lead_context"), detailed=source is not None)
                    if mode != "off" and not warnings else {})
    roles = {who: dict(model=model, seniority=m["seniority"], family_rank=model_rank(model, cfg.get("model_roles")))
             for who, m in cfg["members"].items() if "model" in m and (model := effective_model(m))}
    return {"project": cfg["meta"]["project"], "dead": warnings, "lead_wake": lw_status,
            **({"embedded": local} if local else {}),
            **({"remote": remote} if remote else {}),
            **({"model_roles": roles} if roles else {}),
            "loop": {"mode": mode, "beat": of_loop.get("beat"), **({"gap": gap} if gap else {})},
            "states": {w: display_reading(s) for w, s in seen.items()}, "plain": {w: text for w, (text, _) in activity.items()},
            "idle_cache": risks, **({"undelivered": waiting} if waiting else {}),
            "activity_since": {w: at for w, (_, at) in activity.items()},
            "names": {i: shown(m, seen.get(i), of_loop.get("shuffled")) for i, m in cfg["members"].items()},
            "out": {w: m["out"] for w, m in cfg["members"].items() if m.get("out")},
            "idle_ok": idle_ok_map, "rest": rest,
            "leads": {name: cfg["meta"].get("lead_panes", {}).get(name) for name in cfg["meta"]["lead"]},
            "lead_context": lead_context,
            "members": has, "tasks": tasks, "ended": ended,
            "machines": machine_rows(cfg, leases, use, busy, observations, plugins_enabled, held)}


def task_rows(blocked, misfit, member_free, preferred_free, /, db, cfg, states, reservations):
    tasks = []
    warnings = task_activity.warnings(db)
    for t in task_store.open_tasks(db, ordered=True):
        why = review_status(t) if t["state"] == "NOGO" else t["hold"] or t["note"]
        if t["state"] == "READY":
            why = blocked(db, cfg, t)
            if not why and t["member"]:
                owner = called(cfg, t["member"])
                available = any(w != t["member"] and misfit(db, cfg, t, w) is None for w in cfg["members"])
                why = f"{owner} is busy, open to another member" if available else f"goes back to {owner}"
            why = why or ""
            if not why:
                for w in cfg["members"]:
                    if misfit(db, cfg, t, w) is None and member_free(db, cfg, w, t, states, reservations):
                        why = preferred_free(db, cfg, t, states, reservations, w) or ""
                        if why:
                            break
        row = {**dict(t), "why": why}
        if t["state"] == "RUNNING" and t["id"] in warnings:
            row.update(unattended=True, why="nobody is working on it")
        if minimum := assignment.minimum(db, t["id"]):
            row["seniority"] = minimum
        tasks.append(row)
    return tasks


def member_rows(idle_ok_state, rest_until, member_status, /, db, cfg, of_loop, now):
    idle_ok_map, _ = idle_ok_state(db, cfg, now)
    rest = {w: u for w, m in cfg["members"].items()
            if not m.get("out") and not running(db, w) and (u := rest_until(db, cfg, w, now))}
    seen = of_loop.get("states", {})
    activity = {w: member_status(db, cfg, w, display_reading(seen.get(w)), now) for w in cfg["members"]}
    return idle_ok_map, rest, seen, activity


def machine_details(busy_resources, machine_holds_state, /, db, cfg, of_loop, now):
    busy = busy_resources(db, cfg, now)
    plugin_state = of_loop.get("machine_plugins") or {}
    observations = machine_plugins.visible(cfg, plugin_state, now)
    plugins_enabled = any(p.get("enabled", False) for p in cfg.get("machine_plugins", []))
    held_m, _ = machine_holds_state(db, cfg, now)
    return busy, observations, plugins_enabled, held_m


def machine_rows(cfg, leases, use, busy, observations, plugins_enabled, held):
    return {m: {"task": use.get(m),
                "until": leases[m].until if m in use else (held[m]["until"] if m in held else None),
                "hold": held[m]["why"] if m in held else None,
                "busy": busy[m]["why"] if m in busy else None,
                **({"observation": observations.get(m, {"reachability": "unknown", "in_use": False})}
                   if plugins_enabled else {})}
            for m in cfg.get("machines", {})}
