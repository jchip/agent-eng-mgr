"""Checkpoint an opted-in member's context and fence delivery during reset."""

import os
import stat

from domain.idle_cache import deadline
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices, loop_tasks
from store.queue import running, side_running
from store.state import value
from .member_context import direct_clear_report


IDLE = 300
VERIFY = 60
SAVE = "idle-save "
CLEAR = "idle-clear "
RESUME = "idle-resume "


def entry(db, who):
    return (value(db, "idle_rotation") or {}).get(who, {})


def remember(db, who, item):
    value(db, "idle_rotation", {**(value(db, "idle_rotation") or {}), who: item})
    return item


def screen_idle(s):
    return s.get("state") == "idle" and not s.get("draft") and not s.get("dialog")


def waiting_on_log(db, who):
    return any(u["member"] == who and not u.get("ended") for u in (value(db, "untils") or {}).values())


def used(s):
    left = s.get("context_left")
    return ((not s.get("context_unknown") and (s.get("used") or 0) > 0)
            or (type(left) is int and 0 <= left < 100))


def empty(s):
    return not used(s) and (s.get("context_left") == 100 or (s.get("used") == 0 and not s.get("context_unknown")))


def new_session(item, s):
    return bool(item.get("session") and s.get("session") and item["session"] != s["session"])


def episode(who, s):
    return f"{who} {int(s['since'])} {s.get('session', '')}"


def cutoff(cfg, who, s, item):
    end, _ = deadline(cfg, who, s)
    ends = [t for t in (end, item.get("deadline")) if t is not None]
    return min(ends) if ends else None


def due(cfg, who, s, item, now):
    since = s.get("since")
    if since is None or not used(s):
        return False
    if item.get("phase") == "cleared" and not new_session(item, s):
        if max(since, s.get("asked") or 0, s.get("wrote") or 0) <= item["at"]:
            return False
    end = cutoff(cfg, who, s, item)
    return now >= since + min(IDLE, (end - since) / 2 if end is not None else IDLE)


def resume_pending(db, who, item):
    return (item.get("phase") == "cleared" and item.get("key")
            and loop_notices.latest_typed(db, who, Action.NEXT) < item["at"]
            and loop_activity.has_clear_message(db, who))


def permits(db, cfg, who, s, now, what, key):
    """Guard both planned and in-flight actions against stale observations."""
    m = cfg["members"][who]
    rotation = key.startswith((SAVE, CLEAR, RESUME))
    if not m.get("manage_context"):
        return not rotation
    if m.get("out") or not screen_idle(s):
        return False
    item = entry(db, who)
    phase = item.get("phase")
    wait = loop_tasks.waiting_for_member(db, who)
    held = wait and wait["hold"]
    stop = what == Action.STOP and key.startswith("hold-stop ")
    if phase in ("clearing", "blocked"):
        return False
    if what == Action.CLEAR and key.startswith(CLEAR):
        expected = item["key"][len(SAVE):] if phase == "saving" else episode(who, s)
        return (key == CLEAR + expected and used(s) and not held and not s.get("timer_end")
                and (phase == "saving" or due(cfg, who, s, item, now)))
    if stop:
        end = cutoff(cfg, who, s, item)
        return end is None or now < end or not used(s)
    if phase == "saving":
        return False
    if what == Action.SAVE and key.startswith(SAVE):
        end = cutoff(cfg, who, s, item)
        return not held and due(cfg, who, s, item, now) and key == SAVE + episode(who, s) and (end is None or now < end)
    if rotation and not (what == Action.NEXT and resume_pending(db, who, item)
                         and key == RESUME + item["key"][len(CLEAR):]):
        return False
    if what in (Action.SAVE, Action.CLEAR, Action.RESTART, Action.END_WAIT, Action.LATER_CMD, Action.COMPACT):
        return False
    if s.get("timer_end"):
        return False
    if what == Action.NEXT and key.startswith(("next ", "remind ", "side ", "side-wait ", RESUME)) and waiting_on_log(db, who):
        return False
    return not due(cfg, who, s, item, now)


def file_fresh(path, since=0):
    try:
        st = os.stat(path)
        return stat.S_ISREG(st.st_mode) and st.st_size > 0 and st.st_mtime >= since
    except OSError:
        return False


def file_identity(path):
    try:
        st = os.stat(path)
        if stat.S_ISREG(st.st_mode) and st.st_size > 0:
            return [st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size]
    except OSError:
        return None


def source(db, who, s, now, allowed, settle):
    """Validate a handoff again immediately before the clear is claimed."""
    item = entry(db, who)
    cleared = loop_notices.latest_typed(db, who, Action.CLEAR, Action.RESTART)
    since = max(item.get("epoch", 0), cleared)
    tasks = [t for t in (running(db, who), side_running(db, who), loop_tasks.waiting_for_member(db, who)) if t]
    if not tasks:
        path = direct_clear_report(db, who, s, now, settle, managed=True, since=since)
        if path:
            return "report", path
    saved = (value(db, "saved") or {}).get(who)
    if item.get("phase") == "saving":
        since = max(since, item["at"])
    for t in tasks:
        since = max(since, loop_activity.member_start_including_answers(db, t["id"], who) or 0)
    if (saved and saved["at"] > cleared and saved["at"] >= since
            and (not s.get("session") or saved.get("session") == s["session"])
            and file_fresh(saved["file"], since) and allowed(saved, s, now, db, who)):
        return "handoff", saved["file"]


def claim(db, cfg, who, s, now, key, info):
    item = entry(db, who)
    identity = s.get("_model_identity")
    attempt = {**item, "phase": "clearing" if info else "saving", "at": now,
               "session": s.get("session"), "pane": cfg["members"][who].get("pane"),
               "process": identity[:4] if identity else None,
               "deadline": cutoff(cfg, who, s, item), "key": key}
    if info:
        stamp = file_identity(info[1])
        if not stamp:
            return None
        attempt.update(info=list(info), file_identity=stamp)
    return remember(db, who, attempt)


def blocked(db, who, item, why):
    return remember(db, who, {**item, "phase": "blocked", "why": why})


def verified(db, who, item, s, now, n, clear, team):
    """Record a verified reset and publish its handoff in the same transaction."""
    kind, path = item["info"]
    if file_identity(path) != item["file_identity"]:
        return blocked(db, who, item, "the handoff changed or disappeared during the reset")
    n["typed"] = now
    loop_notices.mark_typed(db, n["id"], now)
    clear.finish(db, n, team, (kind, path), None, rotation_at=item["at"])
    return remember(db, who, {"phase": "cleared", "at": now, "epoch": now, "key": item["key"],
                              "session": s.get("session"), "pane": item.get("pane")})


def observe(db, cfg, who, s, now, clear, team):
    item = entry(db, who)
    phase = item.get("phase")
    if phase == "clearing":
        process = s.get("_rotation_process")
        same_process = not item.get("process") or (process and process[:4] == item["process"])
        target_matches = item.get("pane") == cfg["members"][who].get("pane")
        if target_matches and same_process and new_session(item, s) and screen_idle(s) and empty(s):
            n = dict(loop_notices.by_key(db, item["key"]))
            return verified(db, who, item, s, now, n, clear, team)
        if not target_matches or now >= item["at"] + VERIFY:
            return blocked(db, who, {**item, "session": s.get("session") or item.get("session")}, "the context reset could not be verified")
    elif new_session(item, s):
        return remember(db, who, {"session": s["session"], "epoch": min(now, s.get("since") or now)})
    elif not item:
        at = loop_notices.latest_typed(db, who, Action.CLEAR, Action.RESTART)
        if at and at >= (s.get("since") or now):
            return remember(db, who, {"phase": "cleared", "at": at, "epoch": at, "session": s.get("session")})
        if s.get("session"):
            return remember(db, who, {"session": s["session"]})
    return item


def review(member, flow):
    """Decide the lifecycle before ordinary prompts, including answers and reminders."""
    db, cfg, who, s, now = member.db, member.cfg, member.who, member.s, member.now
    item = observe(db, cfg, who, s, now, flow.clear, flow.team)
    phase = item.get("phase")
    if phase == "clearing":
        return True
    if phase == "blocked":
        alert(member, item)
        return True
    if not (phase == "saving" or (s.get("state") == "idle" and due(cfg, who, s, item, now))):
        return resume(member, item)
    if phase == "saving" and screen_idle(s) and empty(s):
        alert(member, blocked(db, who, item, "the context changed before the reset could be verified"))
        return True
    info = flow.rotation_source(db, who, s, now)
    end = cutoff(cfg, who, s, item)
    if not info and ((end is not None and now >= end) or (end is None and phase == "saving" and now >= item["at"] + IDLE)):
        item = blocked(db, who, {**item, "at": item.get("at", now), "session": s.get("session")},
                       "no fresh handoff before the idle context deadline")
        alert(member, item)
        return True
    if member.pending_stop(db, who)[0]:
        return False
    if screen_idle(s) and member.context.can_type(cfg["members"][who]):
        idle_key = item["key"][len(SAVE):] if phase == "saving" else episode(who, s)
        if info and not s.get("timer_end"):
            member.types(Action.CLEAR, CLEAR + idle_key, None, f"read the {info[0]} after the context reset")
        elif not info and phase != "saving":
            member.types(Action.SAVE, SAVE + idle_key, None, "save a handoff before the idle context expires")
    return True


def alert(member, item):
    member.tell("NOW", f"idle-rotation {member.who} {item['at']}", member.who, None,
                item["why"] + ". Automatic prompts are paused")


def resume(member, item):
    db, cfg, who, s, now = member.db, member.cfg, member.who, member.s, member.now
    if not screen_idle(s) or not resume_pending(db, who, item):
        return False
    if waiting_on_log(db, who) or s.get("timer_end") or member.pending_stop(db, who)[0]:
        return False
    task = running(db, who) or side_running(db, who) or member.pick(db, cfg, who)[0]
    if not task:
        return False
    return member.types(Action.NEXT, RESUME + item["key"][len(CLEAR):], None, "continue from the saved context")
