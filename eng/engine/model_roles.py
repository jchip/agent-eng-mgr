"""Refresh managed roles from a current observation without reassigning work."""
from copy import deepcopy
from dataclasses import replace
import time

from agents.codex_snapshot import SOURCE as SNAPSHOT
from agents.member_probe import external
from domain.model_roles import (UNKNOWN, agy_model_disagrees, assign_roles, blocked, configured_model, effective_model,
                                model_rank, model_target)
from domain.notice import notice
from domain.team import called
from store import notices, shuffle
from store.state import SERVER_PIN, read, value
from .progress import completed

ROLE_FIELDS = ("name", "seniority", "model_seniority", "model_observation")


def refresh(db, seen, current, identities):
    if (not any("model" in m for m in current["members"].values())
            or current != seen.configured or value(db, "mode") == "off" or read(db, "lead_send_active")
            or (seen.server and seen.server != value(db, SERVER_PIN))):
        return seen, None
    edits, pins = {}, {}
    for who, state in seen.states.items():
        member = current["members"][who]
        model = state.get("model")
        if ("model" not in member or state["state"] not in ("idle", "busy", "waiting")
                or state.get("model_source") == SNAPSHOT
                or not isinstance(model, str) or not model.strip() or model.strip() in ("?", "<synthetic>")):
            continue
        model = " ".join(model.split())[:256]
        if not model.isprintable() or model == effective_model(member):
            continue
        if not external(member) and not member.get("send"):
            identity = identities.get(who)
            if not identity or identity[3] != seen.cfg["members"][who].get("pane"):
                continue
            pins[who] = [identity[0], identity[2]]
        edits[who] = {"target": model_target(member), "model": model}
    if not edits:
        return seen, None
    updated = deepcopy(current)
    for who, observation in edits.items():
        updated["members"][who]["model_observation"] = observation
    updated = assign_roles(updated)
    renamed = {who for who in edits if updated["members"][who]["name"] != current["members"][who]["name"]}
    if renamed:
        value(db, "pins", {**(value(db, "pins") or {}), **{who: pins[who] for who in renamed if who in pins}})
        shuffle.remember_names(db, current, updated, seen.now)
    for who in edits:
        placed, member = seen.cfg["members"][who], updated["members"][who]
        for key in ROLE_FIELDS:
            placed.pop(key, None)
            if key in member:
                placed[key] = member[key]
    return replace(seen, configured=updated), updated


def unknown_notices(cfg):
    return [notice("LATER", f"model role {who} {model}", who, None,
                   f"{m['name']}: {model} is reserved for automatic reviews" if blocked(model) else
                   f"{m['name']}: unknown model family for {model}", "lead")
            for who, m in cfg["members"].items() if "model" in m
            if model_rank(model := effective_model(m), cfg.get("model_roles")) == UNKNOWN]


def read_agy(reading, cfg, server):
    samples = {}
    for who, member in cfg["members"].items():
        if member.get("agent") == "agy" and member.get("pane") and configured_model(cfg, who):
            sample = reading(cfg, member["pane"], server)
            completed()
            if sample:
                samples[who] = sample
    return samples


def agy_notices(db, seen, current):
    """Retain a warning until the model matches or its member, target or session changes."""
    previous = value(db, "agy_model_warnings") or {}
    active, found = {}, []
    server = value(db, SERVER_PIN)
    replaced = value(db, "replaced") or {}
    for who, member in current["members"].items():
        placed = seen.cfg["members"].get(who, {})
        if member.get("agent") != "agy" or placed.get("agent") != "agy" or not (pane := placed.get("pane")):
            continue
        target = configured_model(current, who)
        if not target or target != configured_model(seen.configured, who):
            continue
        if (member.get("pane") != seen.configured["members"][who].get("pane") or not server
                or (seen.server and seen.server != server) or replaced.get(who) != seen.baseline.replaced.get(who)):
            continue
        scope = [server, pane, target]
        old = previous.get(who, {})
        sample = (seen.agy_models or {}).get(who, {}) if seen.server == server else {}
        if not sample and seen.states.get(who, {}).get("state") == "gone":
            continue
        session = sample.get("session")
        disagrees = agy_model_disagrees(target, sample.get("model"), sample.get("effort"), current.get("model_roles"))
        if old.get("scope") == scope and (not session or old["session"] == session) and disagrees is not False:
            active[who] = old
        elif session and disagrees:
            key = f"agy model {who} {seen.now}"
            active[who] = dict(scope=scope, session=session, key=key)
            model, effort = " ".join(sample["model"].split()), sample.get("effort")
            label = f"{model} · {effort}" if effort else model
            text = f"AEM observed {label} for {called(current, who)}. Check the agy model picker for the configured {target}."
            found.append(notice("NOW", key, who, None, text, "lead"))
    _save_agy_warnings(db, previous, active, seen.now)
    return found


def retire_stale_agy_warnings(db, start, current):
    """The owner can retire invalid warnings even when it discards a round."""
    previous = value(db, "agy_model_warnings") or {}
    if not previous:
        return
    server, replaced = value(db, SERVER_PIN), value(db, "replaced") or {}
    active = {}
    for who, warning in previous.items():
        old = start.configured["members"].get(who, {})
        member = current["members"].get(who, {})
        if (member.get("agent") == "agy" and member.get("pane") == old.get("pane")
                and warning["scope"][0] == server and warning["scope"][2] == configured_model(current, who)
                and replaced.get(who) == start.baseline.replaced.get(who)):
            active[who] = warning
    _save_agy_warnings(db, previous, active, time.time())


def _save_agy_warnings(db, previous, active, now):
    if active != previous:
        for who, item in previous.items():
            if active.get(who) != item:
                notices.retire_key(db, item["key"], now)
        value(db, "agy_model_warnings", active)
