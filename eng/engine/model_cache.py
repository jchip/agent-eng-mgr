"""Retain Claude model readings for the same configured member and process."""

from agents.member_probe import external
from store.state import value


def model_config(member):
    """Only a configured native Claude member can own a retained model."""
    if not member or external(member) or member.get("send") or member.get("restart") or not member.get("name"):
        return None
    return [member["name"], member.get("pane")]


def retain_models(model_config, /, cfg, states, cache):
    members = cfg["members"]
    saved = {who: item for who, item in cache.items() if model_config(members.get(who)) is not None
             and item.get("config") == model_config(members[who])}
    for who, state in states.items():
        identity = state.pop("_model_identity", None)
        if identity and any(members.get(who, {}).get(k) for k in ("manage_context", "send", "restart")):
            state["_rotation_process"] = identity[:4]
        config = model_config(members.get(who))
        if not config:
            continue
        model = state.get("model")
        old = saved.get(who)
        if old and ((identity and old.get("identity") != identity) or (not identity and model)):
            saved.pop(who)
        if not identity:
            continue
        if isinstance(model, str) and model.strip() and model != "<synthetic>":
            saved[who] = dict(config=config, identity=identity, model=model)
        elif (old := saved.get(who)) and old.get("identity") == identity:
            state["model"] = old["model"]
    return saved


def invalidate_models(model_config, /, db, old, new):
    """Forget models when a configured member or its agent identity changes."""
    before, after = old.get("members", {}), new.get("members", {})
    changed = set()
    for who in before.keys() | after.keys():
        was, member = before.get(who, {}), after.get(who, {})
        if model_config(was) != model_config(member) or (("model" in was or "model" in member) and was != member):
            changed.add(who)
    if not changed:
        return
    epochs = value(db, "claude_model_epochs") or {}
    value(db, "claude_model_epochs", {**epochs, **{who: epochs.get(who, 0) + 1 for who in changed}})
    cache = value(db, "claude_models") or {}
    kept = {who: item for who, item in cache.items() if who not in changed}
    if kept != cache:
        value(db, "claude_models", kept)
    states = value(db, "states") or {}
    updated = {who: ({k: v for k, v in state.items() if k not in ("model", "model_source", "effort")} if who in changed else state)
               for who, state in states.items()}
    if updated != states:
        value(db, "states", updated)
