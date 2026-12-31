"""Refresh managed roles from a current observation without reassigning work."""
from copy import deepcopy
from dataclasses import replace

from agents.codex_snapshot import SOURCE as SNAPSHOT
from agents.member_probe import external
from domain.model_roles import UNKNOWN, assign_roles, blocked, effective_model, model_rank, model_target
from domain.notice import notice
from store import shuffle
from store.state import read, value

ROLE_FIELDS = ("name", "seniority", "model_seniority", "model_observation")


def refresh(db, seen, current, identities):
    if (not any("model" in m for m in current["members"].values())
            or current != seen.configured or value(db, "mode") == "off" or read(db, "lead_send_active")
            or (seen.server and seen.server != value(db, "tmux"))):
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
    return [notice("NOW", f"model role {who} {model}", who, None,
                   f"{m['name']}: {model} is reserved for automatic reviews" if blocked(model) else
                   f"{m['name']}: unknown model family for {model}", "lead")
            for who, m in cfg["members"].items() if "model" in m
            if model_rank(model := effective_model(m), cfg.get("model_roles")) == UNKNOWN]
