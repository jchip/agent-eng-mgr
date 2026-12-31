"""One early warning when a verified lead has little context left, and the compaction requests. The cache alert is separate."""
import uuid

from agents import lead_input
from domain.notice import notice
from store import loop_notices, notices
from store.state import read, value

LOW = 20
RECOVERED = 25              # a reading that moves around the limit is still the same warning
STATE = "lead_low_context"


def _left(seen):
    """Only a percentage that the assistant itself shows. A missing one says nothing."""
    left = seen.get("context_left") if seen and seen.get("state") in ("idle", "busy") else None
    return left if type(left) is int and 0 <= left <= 100 else None


def _pane(cfg, who):
    return cfg["meta"].get("lead_panes", {}).get(who) if who in cfg["meta"].get("lead", ()) else None


def _limit(cfg, who):
    return cfg.get("limits", {}).get("lead_compact_percent", {}).get(who)


def _of_low_context(req):
    """Automatic, or asked for while the context was low. A request at a healthy level is somebody's own decision."""
    return bool(req.get("automatic") or req.get("low_context"))


def intent(seen, now):
    """An automatic request. Only a fresh reading decides whether it is sent, so its age says nothing."""
    return dict(pin=seen["pin"], session=seen.get("session"), at=now, status="pending", automatic=True, low_context=True)


def is_low(db, who, seen):
    """Whether this reading belongs to a low episode. A healthy one never does, even if no round has seen the recovery."""
    left, item = _left(seen), (read(db, STATE) or {}).get(who)
    episode = bool(item and item["pin"] == seen["pin"])
    return episode if left is None else left <= LOW or (episode and left < RECOVERED)


def stale_request(req, seen):
    """True when another session, or for a low-context request another process or a verified recovery, ends it."""
    if not seen or req.get("status") not in ("pending", "sending"):
        return False
    if req.get("session") and seen.get("session") and seen["session"] != req["session"]:
        return True
    left = _left(seen)
    return _of_low_context(req) and (req.get("pin") != seen["pin"] or (left is not None and left >= RECOVERED))


def _wanted(db, cfg, who, item, seen, prior):
    """Whether this reading allows an automatic compaction for its low episode. A possibly sent one is never repeated."""
    limit, left = _limit(cfg, who), _left(seen)
    return bool(limit and item and not item.get("compacted") and left is not None and max(left, item["left"]) <= limit
                and item["pin"] == seen["pin"] and item.get("session") == seen.get("session")
                and prior.get("status") not in ("sending", "uncertain") and not read(db, "lead_notice_uncertain")
                and not (prior.get("uncertain") and prior.get("pin") == seen["pin"])
                and lead_input.available(seen["agent"]))


def track(db, cfg, readings, now):
    """Warn once per lead and session, and queue or retire low-context compactions."""
    if read(db, "mode") != "live":
        return
    before, saved = read(db, STATE) or {}, read(db, "lead_compact_requests") or {}
    low, requests = {}, dict(saved)
    for who in {**before, **readings, **saved}:
        item, seen, pane, req = before.get(who), readings.get(who), _pane(cfg, who), requests.get(who, {})
        if req.get("status") == "pending" and _of_low_context(req) and (
                req["pin"][1] != pane or stale_request(req, seen) or (req.get("automatic") and not _limit(cfg, who))):
            del requests[who]
            req = {}
        if not pane:
            continue
        session = seen and seen.get("session")
        if item and (item["pin"][1] != pane or (seen and seen["pin"] != item["pin"])
                     or (session and item.get("session") and session != item["session"])):
            item = None
        left, new = _left(seen), False
        if item and left is not None:
            item = dict(item, left=left) if left < RECOVERED else None
        elif left is not None and left <= LOW:
            item, new = dict(pin=seen["pin"], left=left, key=f"lead context {who} {uuid.uuid4().hex}"), True
        if not item:
            continue
        low[who] = item = dict(item, session=session) if session else item
        if req.get("status") != "pending" and seen and _wanted(db, cfg, who, item, seen, req):
            req = requests[who] = intent(seen, now)
        if new:
            action = ("Compaction is queued until idle." if req.get("status") == "pending"
                      else "Then compact, or continue in a fresh session with a handoff.")
            text = f"{who}: only {left}% of the context is left. Finish the current step and save the open work. {action}"
            loop_notices.insert(db, now, notice("NOW", item["key"], None, None, text, "lead"))
    for who, item in before.items():
        if low.get(who, {}).get("key") != item["key"]:
            notices.retire_key(db, item["key"], now)
    if requests != saved:
        value(db, "lead_compact_requests", requests)
    if low != before:
        value(db, STATE, low)


def take(db, cfg, who, seen, now, ttl):
    """Mark the compaction that this idle reading allows as sending. Returns its deadline, or None."""
    requests = dict(read(db, "lead_compact_requests") or {})
    request = requests.get(who, {})
    if stale_request(request, seen):
        del requests[who]
        value(db, "lead_compact_requests", requests)
        return None
    manual = request.get("status") == "pending" and not request.get("automatic")
    if not manual:
        if not _wanted(db, cfg, who, (read(db, STATE) or {}).get(who), seen, request):
            return None
        request = requests[who] = intent(seen, now)
    expiry = min(request["at"] + ttl, seen.get("cache_ends") or float("inf"))
    if request["pin"] != seen["pin"] or now < request["at"] or expiry - now <= 10:
        if manual:                  # an automatic one waits for the next turn
            request["status"] = "expired"
            value(db, "lead_compact_requests", requests)
        return None
    if request.get("session") and not seen.get("session"):
        return None
    request["status"] = "sending"
    value(db, "lead_compact_requests", requests)
    return expiry


def finish(db, who, pin, result, current):
    """Keep a blocked request unless the last reading ends it. A sent one counts for the low episode."""
    requests = dict(read(db, "lead_compact_requests") or {})
    item = requests.get(who, {})
    if item.get("status") != "sending" or item.get("pin") != pin:
        return
    if result != "blocked":
        item.update(status="done", uncertain=result == "uncertain")
        low = read(db, STATE) or {}
        if low.get(who, {}).get("pin") == pin:
            low[who]["compacted"] = True
            value(db, STATE, low)
    elif stale_request(item, current):
        del requests[who]
    else:
        item["status"] = "pending"
    value(db, "lead_compact_requests", requests)


def visible(db, cfg):
    """{lead: percent left} for the dashboard, also after the lead read the notice."""
    if read(db, "mode") != "live":
        return {}
    return {who: item["left"] for who, item in (read(db, STATE) or {}).items() if item["pin"][1] == _pane(cfg, who)}
