"""Offer side work while a member is idle in an active log wait."""
from domain.notice import notice
from domain.values import ActionKind as Action
from store import loop_notices
from store.queue import running, side_running
from store.state import value

PREFIX = "side-wait "
MIN_WAIT = 180


def main_wait(db, who):
    main = running(db, who)
    wait = (value(db, "untils") or {}).get(str(main["id"])) if main else None
    return main, wait


def offer(db, cfg, who, state, now, pick):
    """Return the side task and a stable key for this wait and task pair."""
    member = cfg["members"].get(who)
    since = state.get("since")
    if not member or member.get("out") or state.get("state") != "idle" or since is None:
        return None, None
    main, wait = main_wait(db, who)
    if (not wait or side_running(db, who) or wait["member"] != who or wait.get("ended") or now >= wait["by"]
            or now - max(since, wait["at"]) < MIN_WAIT):
        return None, None
    task, _ = pick(db, cfg, who, side_only=True)
    if task is None:
        return None, None
    return task, f"{PREFIX}{who} {main['id']} {wait['id']} {task['id']}"


def matches(db, cfg, state, notice, now, pick):
    if notice["types"] != Action.NEXT:
        return False
    task, key = offer(db, cfg, notice["member"], state, now, pick)
    return task is not None and notice["key"] == key and notice["task"] == task["id"]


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
