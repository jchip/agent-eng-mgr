"""Apply lead cache observations after the terminal read completes."""
from store.state import SERVER_PIN, read, value
from .delivery_workers import inline, transaction


def update_episode(old, seen, now):
    """Every finished turn restarts the age, but not a process restart of AEM. A turn that only answers a cache
    alert or compacts (wake_until, wake_busy) does not allow another alert, or alerts would cause each other."""
    if not seen or seen["state"] not in ("idle", "busy"):
        return old
    agent = seen.get("agent")
    if not old or old.get("pin") != seen["pin"] or old.get("agent", agent) != agent:
        return dict(pin=seen["pin"], agent=agent, at=now, state=seen["state"], alerted=False, asked=seen.get("asked"),
                    used=seen.get("used"), context_left=seen.get("context_left"))
    item = dict(old)
    activity = (item.get("state") == "busy" and seen["state"] == "idle")
    activity |= bool(seen.get("asked") and seen.get("asked") != item.get("asked"))
    for field in ("used", "context_left"):
        if seen.get(field) is not None and item.get(field) is not None and seen[field] != item[field]:
            activity = True
    if seen["state"] == "busy" and now <= item.get("wake_until", 0):
        item["wake_busy"] = True
    own_wake = now <= item.get("wake_until", 0) or (item.get("wake_busy") and item.get("state") == "busy")
    if activity:
        item.update(at=now, alerted=bool(own_wake and item.get("alerted")))
    if item.get("wake_busy") and item.get("state") == "busy" and seen["state"] == "idle":
        item.pop("wake_busy", None)
        item.pop("wake_until", None)
    item.update(agent=agent, state=seen["state"], asked=seen.get("asked"), used=seen.get("used"),
                context_left=seen.get("context_left"))
    return item


def observe_round(data, cfg, server, seats, observe, now, retire_alerts, *, owner=inline):
    """Update the cache episodes. Returns the verified readings of the leads, or None when nobody looked."""
    pin = transaction(data, owner, lambda db: read(db, SERVER_PIN) if read(db, "mode") == "live" else None)
    if not pin or server(cfg) != pin:
        return None
    readings = {name: observe(cfg, name, pane, seats(cfg), pin)
                for name, pane in cfg["meta"].get("lead_panes", {}).items() if name in cfg["meta"]["lead"]}

    def apply(db):
        if read(db, "mode") != "live" or read(db, SERVER_PIN) != pin:
            return None
        episodes = dict(read(db, "lead_cache_episodes") or {})
        unavailable = dict(read(db, "lead_cache_unavailable") or {})
        for name, seen in readings.items():
            if seen:
                previous = episodes.get(name, {})
                episodes[name] = update_episode(previous, seen, now)
                if (episodes[name].get("pin") != previous.get("pin")
                        or episodes[name].get("at") != previous.get("at")):
                    unavailable.pop(name, None)
                    if seen["state"] == "idle" or not episodes[name].get("wake_until"):     # its own turn may still read it
                        retire_alerts(db, name, now)
        value(db, "lead_cache_unavailable", unavailable)
        value(db, "lead_cache_episodes", episodes)
        return readings

    return transaction(data, owner, apply)
