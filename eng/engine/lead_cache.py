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
from . import lead_cache_observation, lead_low_context, lead_reset
from .delivery_workers import inline, transaction
from .lead_cache_observation import update_episode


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


def observe_round(data, cfg, server, seats, observe, now, *, owner=inline):
    return lead_cache_observation.observe_round(data, cfg, server, seats, observe, now, retire_alerts, owner=owner)


def claim(data, team, server, seats, observe, waiter_alive, now, who, kind, *, owner=inline):
    from engine.lead_cache_policy import alert_due
    cfg = team()
    pane = cfg["meta"].get("lead_panes", {}).get(who)
    if who not in cfg["meta"].get("lead", ()) or not pane:
        return None

    def eligible(db):
        pin = read(db, SERVER_PIN)
        if (read(db, "mode") == "live" and pin and not waiter_alive(db, now)
                and not read(db, "lead_send_active") and not lead_reset.blocks_upkeep(db, cfg, who, now)):
            return pin

    pin = transaction(data, owner, eligible)
    if not pin or server(cfg) != pin:
        return None
    seen = observe(cfg, who, pane, seats(cfg), pin)
    if not seen or seen["state"] != "idle":
        return None

    def reserve(db):
        if team() != cfg or eligible(db) != pin:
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

    return transaction(data, owner, reserve)


def same_context(current, observed):
    return (all(current.get(k) == observed.get(k) for k in ("asked", "used", "context_left", "session"))
            and type(current.get("context_left")) is type(observed.get("context_left")))


def deliver_claim(data, team, server, seats, observe, send, waiter_alive, now, claim, *, owner=inline):
    who, kind = claim["who"], claim["kind"]
    key = f"lead cache {who} {uuid.uuid4().hex}"
    cfg = team()
    pane = cfg["meta"].get("lead_panes", {}).get(who)
    current = observe(cfg, who, pane, seats(cfg), claim["pin"]) if pane else None
    server_pin = server(cfg)
    if current and current.get("cache_ends"):
        claim["expiry"] = min(claim["expiry"], current["cache_ends"])

    def authorize(db):
        ready = (cfg["meta"] == claim["cfg"]["meta"] and cfg.get("limits") == claim["cfg"].get("limits")
                 and read(db, "mode") == "live" and read(db, SERVER_PIN) == claim["pin"]
                 and team() == cfg and server_pin == claim["pin"] and current and current["pin"] == claim["seen"]["pin"]
                 and current["state"] == "idle" and same_context(current, claim["seen"]) and not waiter_alive(db, now())
                 and not lead_reset.blocks_upkeep(db, cfg, who, now())
                 and claim["expiry"] - now() > 10)
        if ready and kind == "alert":
            add_notice(db, who, key, now(), claim["expiry"])
        return ready

    ready = transaction(data, owner, authorize)
    result = send(cfg, who, current, kind, claim["expiry"]) if ready else "blocked"

    def finish(db):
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
    transaction(data, owner, finish)
    return result


def claim_notice(data, team, server, seats, observe, checks, now, who, *, owner=inline):
    cfg = team()
    pane = cfg["meta"].get("lead_panes", {}).get(who)
    chosen = PROFILES.get(cfg["meta"].get("lead_agents", {}).get(who))
    if not pane or who not in cfg["meta"].get("lead", ()) or not chosen or not chosen.external:
        return None

    def eligible(db):
        pin = read(db, SERVER_PIN)
        state = dict(read(db, "lead_wake") or {})
        if (read(db, "mode") == "live" and pin and not read(db, "lead_send_active")
                and not read(db, "lead_notice_uncertain") and not checks.waiter_alive(db, now)
                and not lead_reset.blocks_upkeep(db, cfg, who, now)
                and checks.waiting_notices(db, now)[0] and checks.due(state, now)):
            return pin

    pin = transaction(data, owner, eligible)
    if not pin or server(cfg) != pin:
        return None
    seen = observe(cfg, who, pane, seats(cfg), pin)
    if not seen or seen["state"] != "idle":
        return None

    def reserve(db):
        if team() != cfg or eligible(db) != pin:
            return None
        value(db, "lead_send_active", {"who": who, "kind": "notice", "pid": os.getpid()})
        return dict(pin=pin, seen=seen, who=who, cfg=cfg)

    return transaction(data, owner, reserve)


def deliver_notice(data, team, server, seats, observe, send, checks, now, claim, *, owner=inline):
    who = claim["who"]
    cfg = team()
    pane = cfg["meta"].get("lead_panes", {}).get(who)
    seen = observe(cfg, who, pane, seats(cfg), claim["pin"]) if pane else None
    server_pin = server(cfg)

    def authorize(db):
        state = dict(read(db, "lead_wake") or {})
        return (cfg["meta"] == claim["cfg"]["meta"] and read(db, "mode") == "live"
                 and team() == cfg and read(db, SERVER_PIN) == claim["pin"] and server_pin == claim["pin"]
                 and seen and seen["pin"] == claim["seen"]["pin"] and seen["state"] == "idle"
                 and not checks.waiter_alive(db, now()) and checks.waiting_notices(db, now())[0]
                 and not lead_reset.blocks_upkeep(db, cfg, who, now())
                 and checks.due(state, now()))
    ready = transaction(data, owner, authorize)
    result = send(cfg, who, seen, "notice", now() + 30) if ready else "blocked"

    def finish(db):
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
    transaction(data, owner, finish)
    if result == "unavailable":
        owner(lambda: checks.record_blocked(now(), f"no trusted lead sender for {seen['agent']}"))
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
