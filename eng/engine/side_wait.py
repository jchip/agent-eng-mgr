"""Offer side work while a member is idle in an active log wait."""
import time

from domain.notice import notice
from domain.terminal import endpoint
from domain.values import ActionKind as Action
from store import loop_notices
from store.queue import running, side_running
from store.state import value
from . import ready_assignment

PREFIX = "side-wait "
MIN_WAIT = 180


def main_wait(db, who):
    main = running(db, who)
    wait = (value(db, "untils") or {}).get(str(main["id"])) if main else None
    return main, wait


def eligible_wait(db, cfg, who, state, now):
    member = cfg["members"].get(who)
    since = state.get("since")
    if not member or member.get("out") or state.get("state") != "idle" or since is None:
        return None, None
    main, wait = main_wait(db, who)
    if (not wait or side_running(db, who) or wait["member"] != who or wait.get("ended") or now >= wait["by"]
            or now - max(since, wait["at"]) < MIN_WAIT):
        return None, None
    return main, wait


def offer(db, cfg, who, state, now, pick):
    """Return the side task and a stable key for this wait and task pair."""
    main, wait = eligible_wait(db, cfg, who, state, now)
    if not wait:
        return None, None
    task, _ = pick(db, cfg, who, side_only=True)
    if task is None:
        return None, None
    return task, f"{PREFIX}{who} {main['id']} {wait['id']} {task['id']}"


def matches(db, cfg, state, notice, now, pick):
    if notice["types"] != Action.NEXT:
        return False
    task, key = offer(db, cfg, notice["member"], state, now, pick)
    return (task is not None and notice["task"] == task["id"]
            and notice["key"] == ready_assignment.key(db, notice["member"], task["id"], key))


def claimed(db, key):
    marker = loop_notices.by_key(db, f"claim {key}")
    return bool(marker and marker["told"])


def claim(db, wake, now):
    """Persist an external delivery attempt without recording it as typed."""
    key = f"claim {wake['key']}"
    loop_notices.insert(db, now, notice("LATER", key, wake["member"], wake["task"], "", ""))
    marker = loop_notices.by_key(db, key)
    if marker["told"]:
        return False
    loop_notices.mark_told(db, marker["id"], now)
    return True


def release(db, key):
    marker = loop_notices.by_key(db, f"claim {key}")
    loop_notices.mark_told(db, marker["id"], 0)


def ready_to_send(job, flow, data, cfg, configured, look):
    who = job["who"]
    member = cfg["members"].get(who, {})
    if (endpoint(cfg), member) != job["side_wait_target"]:
        return False
    if member.get("state"):
        fresh = look(member, None) or {}
        since, session = job["side_wait_state"]
        if fresh.get("state") != "idle" or fresh.get("since") not in (None, since) or fresh.get("session") not in (None, session):
            return False
    with data() as db:
        return _claim_send(db, job, flow, configured)


def _claim_send(db, job, flow, configured):
    """Fence a non-clearing send before invoking an external command."""
    if value(db, "mode") != "live":
        return False
    who, key = job["who"], job["key"]
    cfg = flow.team()
    member = cfg["members"].get(who, {})
    if member != configured["members"].get(who) or endpoint(cfg) != endpoint(configured):
        return False
    observed = (value(db, "states") or {}).get(who, {})
    n = loop_notices.by_key(db, key)
    if not n or n["typed"] is not None:
        return False
    if (observed.get("since"), observed.get("session")) != job["side_wait_state"]:
        return False
    if not matches(db, cfg, observed, n, time.time(), flow.pick):
        return False
    if flow.never_type(db, who, observed["state"], what=Action.NEXT, answer=True):
        return False
    return claim(db, n, time.time())
