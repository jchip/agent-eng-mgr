"""Durable cache episodes and guarded lead compaction."""
import os
import time
import uuid

from agents import lead_input
from domain.assistants import PROFILES
from domain.errors import No
from domain.team import lead_only
from domain.usage import counted
from store.state import REFRESH_CLAIM, SERVER_PIN, read, value
from . import lead_low_context, lead_reset


def request(data, team, observe, server, seats, now, who):
    cfg = team()
    lead_only(cfg, who, "request compaction")
    recover(data, pid_alive)
    pane = cfg["meta"].get("lead_panes", {}).get(who)
    if not pane:
        raise No("lead has no pinned pane")
    with data() as db:
        pin = read(db, SERVER_PIN)
        if read(db, "mode") != "live" or not pin or server(cfg) != pin:
            raise No("lead compaction requires live mode and the pinned terminal server")
        seen = observe(cfg, who, pane, seats(cfg), pin)
        if not seen or seen["state"] not in ("idle", "busy"):
            raise No("lead pane is not a verified agent")
        if not lead_input.available(seen["agent"]):
            raise No(f"no trusted lead sender for {seen['agent']}")
        if lead_reset.blocks_upkeep(db, cfg, who, now):
            raise No("lead checkpoint is in progress")
        requests = dict(read(db, "lead_compact_requests") or {})
        prior = requests.get(who, {})
        ttl = cfg.get("limits", {}).get("cache_minutes", {}).get(who, 30) * 60
        if prior.get("status") == "sending" or (prior.get("status") == "pending" and not prior.get("automatic")
                and prior.get("pin") == seen["pin"] and 0 <= now - prior.get("at", now) < ttl):
            raise No("lead compaction is already pending")
        requests[who] = dict(pin=seen["pin"], session=seen.get("session"), at=now, status="pending",
                             low_context=lead_low_context.is_low(db, who, seen))
        value(db, "lead_compact_requests", requests)
    return "compaction requested; it will be sent when the lead is idle"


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


def observe_round(data, cfg, server, seats, observe, now):
    """Update the cache episodes. Returns the verified readings of the leads, or None when nobody looked."""
    with data() as db:
        pin = read(db, SERVER_PIN)
        if read(db, "mode") != "live" or not pin or server(cfg) != pin:
            return None
    readings = {name: observe(cfg, name, pane, seats(cfg), pin)
                for name, pane in cfg["meta"].get("lead_panes", {}).items() if name in cfg["meta"]["lead"]}
    with data() as db:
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


def claim(data, team, server, seats, observe, waiter_alive, now, who, kind):
    from engine.lead_cache_policy import alert_due
    cfg = team()
    pane = cfg["meta"].get("lead_panes", {}).get(who)
    if who not in cfg["meta"].get("lead", ()) or not pane:
        return None
    with data() as db:
        pin = read(db, SERVER_PIN)
        if (read(db, "mode") != "live" or not pin or server(cfg) != pin or waiter_alive(db, now)
                or read(db, "lead_send_active") or lead_reset.blocks_upkeep(db, cfg, who, now)):
            return None
        seen = observe(cfg, who, pane, seats(cfg), pin)
        if not seen or seen["state"] != "idle":
            return None
        episodes = dict(read(db, "lead_cache_episodes") or {})
        episode = episodes.get(who, {})
        ttl = cfg.get("limits", {}).get("cache_minutes", {}).get(who, 30) * 60
        if kind == "compact":
            if not (expiry := lead_low_context.take(db, cfg, who, seen, now, ttl)):
                return None
        else:
            start = update_episode(episode, seen, now).get("at", now)       # a turn may have ended since the last look
            expiry = min(start + ttl, seen.get("cache_ends") or float("inf"))
            if episode.get("pin") != seen["pin"] or not alert_due(start, now,
                    ttl / 60, seen["state"], seen["nonempty"], episode.get("alerted"), expiry):
                return None
            if expiry - now <= 10:
                return None
            episode["alerted"] = True
            value(db, "lead_cache_episodes", episodes)
        value(db, "lead_send_active", {"who": who, "kind": kind, "pid": os.getpid()})
        return dict(pin=pin, seen=seen, expiry=expiry, kind=kind, who=who, cfg=cfg)


def deliver_claim(data, team, server, seats, observe, send, waiter_alive, now, claim):
    who, kind = claim["who"], claim["kind"]
    key = f"lead cache {who} {uuid.uuid4().hex}"
    with data() as db:
        cfg = team()
        pane = cfg["meta"].get("lead_panes", {}).get(who)
        current = observe(cfg, who, pane, seats(cfg), claim["pin"]) if pane else None
        if current and current.get("cache_ends"): claim["expiry"] = min(claim["expiry"], current["cache_ends"])
        unchanged = current and all(current.get(k) == claim["seen"].get(k) for k in ("asked", "used", "context_left", "session"))
        unchanged = unchanged and type(current.get("context_left")) is type(claim["seen"].get("context_left"))
        ready = (cfg["meta"] == claim["cfg"]["meta"] and cfg.get("limits") == claim["cfg"].get("limits")
                 and read(db, "mode") == "live" and read(db, SERVER_PIN) == claim["pin"]
                 and server(cfg) == claim["pin"] and current and current["pin"] == claim["seen"]["pin"]
                 and current["state"] == "idle" and unchanged and not waiter_alive(db, now())
                 and not lead_reset.blocks_upkeep(db, cfg, who, now())
                 and claim["expiry"] - now() > 10)
        if ready and kind == "alert":
            add_notice(db, who, key, now(), claim["expiry"])
    result = send(cfg, who, current, kind, claim["expiry"]) if ready else "blocked"
    with data() as db:
        if kind == "alert":
            if result in ("blocked", "unavailable"):
                retire_notice(db, key, now())
                if result == "unavailable":
                    unavailable = dict(read(db, "lead_cache_unavailable") or {})
                    unavailable[who] = "cache alert unavailable: idle composer could not be verified"
                    value(db, "lead_cache_unavailable", unavailable)
                episodes = dict(read(db, "lead_cache_episodes") or {})
                item = episodes.get(who, {})
                if item.get("pin") == claim["seen"]["pin"] and result == "blocked":
                    item["alerted"] = False
                    value(db, "lead_cache_episodes", episodes)
            elif result == "sent":
                mark_wake(db, who, now(), upkeep=True)
                state = dict(read(db, "lead_wake") or {})
                state.update(tries=(state.get("tries") or 0) + 1, last_at=now(), woke_at=now(), pane=pane)
                value(db, "lead_wake", state)
                _count(db, who, now(), "cache")
        else:
            lead_low_context.finish(db, who, claim["seen"]["pin"], result, current)
            if result == "sent":
                mark_turn(db, who, now(), upkeep=True)
        value(db, "lead_send_active", {})
    return result


def claim_notice(data, team, server, seats, observe, checks, now, who):
    cfg = team()
    pane = cfg["meta"].get("lead_panes", {}).get(who)
    chosen = PROFILES.get(cfg["meta"].get("lead_agents", {}).get(who))
    if not pane or who not in cfg["meta"].get("lead", ()) or not chosen or not chosen.external:
        return None
    with data() as db:
        pin = read(db, SERVER_PIN)
        state = dict(read(db, "lead_wake") or {})
        if (read(db, "mode") != "live" or not pin or server(cfg) != pin or read(db, "lead_send_active")
                or read(db, "lead_notice_uncertain") or checks.waiter_alive(db, now)
                or lead_reset.blocks_upkeep(db, cfg, who, now)
                or not checks.waiting_notices(db, now)[0] or not checks.due(state, now)):
            return None
        seen = observe(cfg, who, pane, seats(cfg), pin)
        if not seen or seen["state"] != "idle":
            return None
        value(db, "lead_send_active", {"who": who, "kind": "notice", "pid": os.getpid()})
        return dict(pin=pin, seen=seen, who=who, cfg=cfg)


def deliver_notice(data, team, server, seats, observe, send, checks, now, claim):
    who = claim["who"]
    with data() as db:
        cfg = team()
        pane = cfg["meta"].get("lead_panes", {}).get(who)
        seen = observe(cfg, who, pane, seats(cfg), claim["pin"]) if pane else None
        state = dict(read(db, "lead_wake") or {})
        ready = (cfg["meta"] == claim["cfg"]["meta"] and read(db, "mode") == "live"
                 and read(db, SERVER_PIN) == claim["pin"] and server(cfg) == claim["pin"]
                 and seen and seen["pin"] == claim["seen"]["pin"] and seen["state"] == "idle"
                 and not checks.waiter_alive(db, now()) and checks.waiting_notices(db, now())[0]
                 and not lead_reset.blocks_upkeep(db, cfg, who, now())
                 and checks.due(state, now()))
    result = send(cfg, who, seen, "notice", now() + 30) if ready else "blocked"
    with data() as db:
        if result == "sent":
            mark_wake(db, who, now())
            state = dict(read(db, "lead_wake") or {})
            state.update(tries=(state.get("tries") or 0) + 1, last_at=now(), woke_at=now(), pane=pane,
                         gone=False, blocked_since=0, blocked_why="")
            value(db, "lead_wake", state)
            _count(db, who, now(), "retry" if state["tries"] > 1 else "notice")
        elif result == "uncertain":
            value(db, "lead_notice_uncertain", {"who": who})
        value(db, "lead_send_active", {})
    if result == "unavailable":
        checks.record_blocked(now(), f"no trusted lead sender for {seen['agent']}")
    return result


def _count(db, who, now, kind):
    value(db, "lead_wakes", counted(read(db, "lead_wakes"), now, who, kind))


def recover(data, alive):
    """A dead sender cannot be retried when delivery may have happened."""
    with data() as db:
        recover_in_db(db, alive)


def recover_in_db(db, alive):
    active = read(db, "lead_send_active") or {}
    # A reset sends under this same lock. An expired claim is either abandoned between
    # transactions or left by a sender that exited the transaction without recording an outcome.
    expired_reset = active.get("kind") == "reset" and time.time() >= active.get("until", float("inf"))
    if not active or alive(active.get("pid")) and not expired_reset:
        return
    if active.get("kind") == "compact":
        requests = dict(read(db, "lead_compact_requests") or {})
        item = requests.get(active.get("who"), {})
        if item.get("status") == "sending":
            item.update(status="done", uncertain=True)
            value(db, "lead_compact_requests", requests)
    if active.get("kind") == "notice":
        value(db, "lead_notice_uncertain", {"who": active.get("who")})
    value(db, "lead_send_active", {})


def require_unfenced(db):
    recover_in_db(db, pid_alive)
    if read(db, "lead_send_active"):
        raise No("a lead delivery is in progress; try again when it finishes")


def require_free(db):
    """For whatever restarts or moves members: no delivery and no assistant refresh is under way."""
    require_unfenced(db)
    if read(db, REFRESH_CLAIM):
        raise No("a refresh is running")


def pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def expire_notices(db, now):
    from store import notices
    deadlines = dict(read(db, "lead_cache_notices") or {})
    expired = [key for key, deadline in deadlines.items() if now >= deadline]
    for key in expired:
        notices.retire_key(db, key, now)
        del deadlines[key]
    if expired:
        value(db, "lead_cache_notices", deadlines)


def add_notice(db, who, key, now, expiry):
    from domain.notice import notice
    from store import loop_notices
    text = f"{who}: idle context cache is nearing expiry. Run aem compact --from {who} to request compaction."
    loop_notices.insert(db, now, notice("NOW", key, None, None, text, "lead"))
    deadlines = dict(read(db, "lead_cache_notices") or {})
    deadlines[key] = expiry
    value(db, "lead_cache_notices", deadlines)


def retire_notice(db, key, now):
    from store import notices
    notices.retire_key(db, key, now)
    deadlines = dict(read(db, "lead_cache_notices") or {})
    deadlines.pop(key, None)
    value(db, "lead_cache_notices", deadlines)


def retire_alerts(db, who, now):
    for key in read(db, "lead_cache_notices") or {}:
        if key.startswith(f"lead cache {who} "):
            retire_notice(db, key, now)


def mark_wake(db, who, now, upkeep=False):
    value(db, "last_lead_prompt", now)
    mark_turn(db, who, now, upkeep)


def mark_turn(db, who, now, upkeep):
    """A sent line starts a turn, even if it is too short for a round to see. Upkeep is an alert or a compaction."""
    episodes = dict(read(db, "lead_cache_episodes") or {})
    if item := episodes.get(who):
        item["at"] = now
        if upkeep:
            item["wake_until"] = now + 30
        else:
            _real_work(item)
        value(db, "lead_cache_episodes", episodes)


def _real_work(item):
    item["alerted"] = False
    item.pop("wake_until", None)
    item.pop("wake_busy", None)


def mark_events(db, shown):
    """New events in the answer to an alert make its turn real work. An item that is only still open does not."""
    if any(n.get("id") and not n["key"].startswith("lead cache ") for n in shown):
        episodes = dict(read(db, "lead_cache_episodes") or {})
        for item in episodes.values():
            if item.get("wake_until"):
                _real_work(item)
        value(db, "lead_cache_episodes", episodes)
