"""Checkpoint an opted-in member's context and fence delivery during reset."""

from domain import assistants
from domain.idle_cache import WAIT_COMPACT, WARNING_SECONDS, deadline
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices, loop_tasks
from store.queue import running, side_running
from store.state import REFRESH_CLAIM, read, value
from . import codex_reset, idle_handoff, ready_assignment, wait_compact
from .member_context import (checkpoint_wanted, direct_clear_report, file_fresh, file_identity, repeated_save,
                             retire_checkpoint, wait_holds)
from .session_activity import fresh

refresh_handoff = idle_handoff.refresh_handoff
IDLE = 300
VERIFY = 60
SAVE = "idle-save "
CLEAR = "idle-clear "
RESUME = "idle-resume "
RESET_ACTIONS = (Action.SAVE, Action.CLEAR, Action.RESTART, Action.END_WAIT, Action.COMPACT)


def entry(db, who):
    return (value(db, "idle_rotation") or {}).get(who, {})


def remember(db, who, item):
    value(db, "idle_rotation", {**(value(db, "idle_rotation") or {}), who: item})
    return item


def screen_idle(s):
    return s.get("state") == "idle" and not s.get("draft") and not s.get("dialog")


def waiting_on_log(db, who):
    return any(u["member"] == who and not u.get("ended") for u in (value(db, "untils") or {}).values())


def measurement(m, s):
    """True for measured use, False for measured empty, None without a reading."""
    left = s.get("context_left") if assistants.member(m).percent else None
    tokens = None if s.get("context_unknown") else s.get("used")
    if tokens is not None and tokens > 0:
        return True
    if type(left) is int and 0 <= left <= 100:
        return left < 100
    if tokens == 0 and (not assistants.member(m).external or m.get("state")):
        return False


def new_session(item, s):
    return bool(item.get("session") and s.get("session") and item["session"] != s["session"])


def episode(who, s):
    return f"{who} {int(s['since'])} {s.get('session', '')}"


def activity(db, who, s, item):
    after = max(item.get("epoch", 0), item.get("recovered_save", 0),
                loop_notices.latest_typed(db, who, Action.CLEAR, Action.RESTART))
    started, reported = loop_activity.member_work_times(db, who)
    prompted = max(started, (value(db, "busy_after_idle") or {}).get(who, 0), s.get("asked") or 0, s.get("wrote") or 0)
    if prompted > after:
        return prompted
    return reported if reported > after else 0


def window(db, cfg, who, s, item, now=None):
    """Return the checkpoint time and earliest usable cache deadline."""
    since = s.get("since")
    pending_end = item.get("deadline")
    if since is None or fresh(db, who, s) is not False:
        return None, pending_end
    if item.get("phase") == "cleared" and item.get("recovered_save") and not activity(db, who, s, item):
        return None, pending_end
    if s.get("idle_since_estimated"):
        work = activity(db, who, s, item)
        if item.get("phase") == "cleared" and not work and "user_prompt" not in s:
            return None, pending_end
        since = work or max(since, item.get("epoch", 0))
    end, _ = deadline(cfg, who, {**s, "since": since})
    if end is None and measurement(cfg["members"][who], s) is None:
        end = since + IDLE
    if pending_end is not None:
        end = min(pending_end, end) if end is not None else pending_end
    begin = since + min(IDLE, (end - since) / 2 if end is not None else IDLE)
    if end is not None and not running(db, who) and not side_running(db, who):
        begin = max(begin, end - WARNING_SECONDS)
    # After a wait, a reset would delay the work that ended it, or come after the cache.
    waited = item.get("waited", -1) >= s["since"] or wait_compact.ended(db, cfg, who)
    if (now is not None and waited and not checkpoint_wanted(db, who, s)
            and (end is not None and now >= end or running(db, who) or side_running(db, who))):
        return None, pending_end
    return since if checkpoint_wanted(db, who, s) else begin, end


def pause_for_checkpoint(db, cfg, who, s, now):
    item = entry(db, who)
    if item.get("phase") in ("clearing", "blocked"):
        return True
    if wait_holds(db, cfg, who, s, now):
        return False
    if item.get("phase") == "saving":
        return True
    begin, _ = window(db, cfg, who, s, item, now)
    return s.get("state") == "idle" and begin is not None and now >= begin


def resume_pending(db, who, item):
    return (item.get("phase") == "cleared" and item.get("key")
            and loop_notices.latest_typed(db, who, Action.NEXT) < item["at"]
            and loop_activity.has_clear_message(db, who))


def resume_prefix(item):
    return RESUME + item["key"][len(CLEAR):] + " "


def resume_target(db, cfg, who, pick):
    return running(db, who) or side_running(db, who) or pick(db, cfg, who)[0]


def resume_matches(db, cfg, n, pick):
    task = resume_target(db, cfg, n["member"], pick)
    return task is not None and task["id"] == n["task"]


def recovery_key(db, who, item):
    saved = (value(db, "saved") or {}).get(who)
    if saved and saved["at"] > item["at"]:
        return f"{CLEAR}{who} recovery {saved['at']}"


def urgent_stop(db, who, key):
    if key.startswith("hold-stop "):
        return True
    if key.startswith(f"stop {who} "):
        reservation = (value(db, "reservations") or {}).get(key.rsplit(" ", 1)[-1], {})
        return reservation.get("member") == who
    return False


def permits(db, cfg, who, s, now, what, key):
    """Guard both planned and in-flight actions against stale observations."""
    m = cfg["members"][who]
    away = m.get("out") or (read(db, REFRESH_CLAIM) or {}).get("who") == who    # during a refresh all of it waits
    rotation = key.startswith((SAVE, CLEAR, RESUME))
    if key.startswith(WAIT_COMPACT):
        return (not away and screen_idle(s) and entry(db, who).get("phase") not in ("clearing", "blocked")
                and wait_compact.permits(db, cfg, who, s, now, key))
    if what in RESET_ACTIONS and wait_holds(db, cfg, who, s, now):
        return False
    if not m.get("manage_context"):
        return not (what in RESET_ACTIONS and fresh(db, who, s)) and not rotation
    if away or not screen_idle(s):
        return False
    item = entry(db, who)
    phase, held = item.get("phase"), (loop_tasks.waiting_for_member(db, who) or {"hold": ""})["hold"]
    if what == Action.STOP:
        return phase != "clearing" and urgent_stop(db, who, key)
    if codex_reset.changed(m, s, item):
        return False
    if phase == "blocked":
        return (what == Action.CLEAR and key == recovery_key(db, who, item) and not held
                and not s.get("timer_end") and fresh(db, who, s) is False)
    if phase == "clearing":
        return False
    begin, end = window(db, cfg, who, s, item, now)
    due = begin is not None and now >= begin
    if what == Action.CLEAR and key.startswith(CLEAR):
        expected = item["key"][len(SAVE):] if phase == "saving" else episode(who, s)
        return (key == CLEAR + expected and begin is not None and not held and not s.get("timer_end")
                and (phase == "saving" or due))
    if phase == "saving":
        return False
    if what == Action.SAVE and key.startswith(SAVE):
        return not held and due and key == SAVE + episode(who, s) and (end is None or now < end)
    if rotation and not (what == Action.NEXT and resume_pending(db, who, item) and key.startswith(resume_prefix(item))):
        return False
    if what in (Action.SAVE, Action.CLEAR, Action.RESTART, Action.END_WAIT, Action.LATER_CMD, Action.COMPACT):
        return False
    if s.get("timer_end"):
        return False
    if what == Action.NEXT and key.startswith("remind "):
        if phase == "cleared":
            if not loop_activity.member_started_after(db, who, item["epoch"]):
                return False
        elif begin is not None:
            return False
    if what == Action.NEXT and key.startswith(("next ", "remind ", "side ", "side-wait ", RESUME)) and waiting_on_log(db, who):
        return False
    return not due or wait_holds(db, cfg, who, s, now)


def source(db, who, s, now, allowed, settle):
    """Validate a handoff again immediately before the clear is claimed."""
    item = entry(db, who)
    cleared = loop_notices.latest_typed(db, who, Action.CLEAR, Action.RESTART)
    since = max(item.get("epoch", 0), cleared)
    tasks = [t for t in (running(db, who), side_running(db, who), loop_tasks.waiting_for_member(db, who)) if t]
    if not tasks and item.get("phase") != "blocked":
        path = direct_clear_report(db, who, s, now, settle, managed=True, since=since)
        if path:
            return "report", path
    saved = (value(db, "saved") or {}).get(who)
    if item.get("phase") == "saving":
        since = max(since, item["at"])
    elif item.get("phase") == "blocked":
        if not recovery_key(db, who, item):
            return None
        since = max(since, item["at"])
    for t in tasks:
        since = max(since, loop_activity.member_start_including_answers(db, t["id"], who) or 0)
    if (saved and saved["at"] > cleared and saved["at"] >= since
            and (not s.get("session") or saved.get("session") == s["session"])
            and loop_notices.latest_typed(db, who, Action.NEXT) <= saved["at"]
            and file_fresh(saved["file"], since) and allowed(saved, s, now, db, who)):
        return "handoff", saved["file"]


def claim(db, cfg, who, s, now, key, info):
    item = entry(db, who)
    identity = s.get("_model_identity") or s.get("_rotation_process")
    _, end = window(db, cfg, who, s, item, now)
    attempt = {**idle_handoff.unproven(item), "phase": "clearing" if info else "saving", "at": now,
               "session": s.get("session"), "pane": cfg["members"][who].get("pane"),
               "process": identity[:4] if identity else None, "deadline": end, "key": key}
    if info:
        stamp = file_identity(info[1])
        if not stamp:
            return None
        attempt.update(info=list(info), file_identity=stamp)
        if info[0] == "report" and cfg["members"][who].get("agent") == "codex":
            codex_reset.original(db, who, item, attempt)
    return remember(db, who, attempt)


def blocked(db, who, item, why, now):
    return remember(db, who, {**item, "phase": "blocked", "why": why, "at": now})


def verified(db, who, item, s, now, n, clear, team):
    """Record a verified reset and publish its handoff in the same transaction."""
    kind, path = item["info"]
    if file_identity(path) != item["file_identity"]:
        why = "the handoff changed or disappeared during the reset"
        return item if item.get("phase") == "blocked" else blocked(db, who, item, why, now)
    n["typed"] = now
    loop_notices.mark_typed(db, n["id"], now)
    at = item.get("claimed", item["at"])
    clear.finish(db, n, team, (kind, path), None, rotation_at=at)
    retire_checkpoint(db, who, item["key"][len(CLEAR):], at)
    return remember(db, who, {"phase": "cleared", "at": now, "epoch": now, "key": item["key"], **idle_handoff.evidence(item),
                              "session": s.get("session"), "before": item.get("session"), "pane": item.get("pane")})


def observe(db, cfg, who, s, now, clear, team):
    item = entry(db, who)
    m, phase = cfg["members"][who], item.get("phase")
    delayed = codex_reset.pending(item, m.get("agent"))
    if phase == "clearing" or delayed:
        same_process = not item.get("process") or (s.get("_rotation_process") or [])[:4] == item["process"]
        target_matches = item.get("pane") == m.get("pane")
        changed = codex_reset.eligible(db, who, item, s, now) if delayed else new_session(item, s)
        if target_matches and same_process and changed and screen_idle(s) and fresh(db, who, s) is True:
            n = dict(loop_notices.by_key(db, item["key"]))
            return verified(db, who, item, s, now, n, clear, team)
        if phase == "clearing" and (not target_matches or now >= item["at"] + VERIFY):
            old = item if delayed else {**item, "session": s.get("session") or item.get("session")}
            return blocked(db, who, old, "the context reset could not be verified", now)
        return item
    seen = {"session": s["session"]} if not item and s.get("session") else item
    if new_session(item, s):
        seen = dict(session=s["session"], epoch=min(now, s.get("since") or now))
    seen = codex_reset.observed(m, s, seen)
    return remember(db, who, seen) if seen != item else item


def review(member, flow):
    """Decide the lifecycle before ordinary prompts, including answers and reminders."""
    db, cfg, who, s, now = member.db, member.cfg, member.who, member.s, member.now
    item = observe(db, cfg, who, s, now, flow.clear, flow.team)
    phase = item.get("phase")
    if phase == "clearing":
        return True
    if (phase != "blocked" or wait_compact.releases(db, cfg, who, s, now, item)) and wait_holds(db, cfg, who, s, now):
        kept = {k: v for k, v in item.items() if phase not in ("saving", "blocked") or k in ("session", "epoch")}
        return resume(member, remember(db, who, {"session": s.get("session"), **kept, "waited": s["since"]}))
    if phase == "blocked":
        return recover(member, flow, item)
    if (phase == "saving" and item.get("epoch") and not item.get("session")
            and cfg["members"][who].get("agent") == "codex" and item.get("key", "").startswith(SAVE)):
        prior = item["key"][len(SAVE):]
        restored = repeated_save(member, flow, item, prior, CLEAR + prior)
        if restored is None:
            return True
        if restored is not item:
            item, phase = remember(db, who, restored), restored["phase"]
    begin, end = window(db, cfg, who, s, item, now)
    if not (phase == "saving" or (screen_idle(s) and begin is not None and now >= begin)):
        return resume(member, item)
    if phase == "saving" and screen_idle(s) and (held := codex_reset.recheck(member, item, begin, fresh(db, who, s))) is not None:
        if not held:
            alert(member, blocked(db, who, item, "the context changed before the reset could be verified", now))
        return not member.pending_stop(db, who)[0]
    info = flow.rotation_source(db, who, s, now)
    if not info and ((end is not None and now >= end) or (end is None and phase == "saving" and now >= item["at"] + IDLE)):
        alert(member, blocked(db, who, {**item, "session": s.get("session")}, wait_compact.DEADLINE, now))
        return not member.pending_stop(db, who)[0]
    if member.pending_stop(db, who)[0]:
        return False
    if screen_idle(s) and member.context.can_type(cfg["members"][who]):
        idle_key = item["key"][len(SAVE):] if phase == "saving" else episode(who, s)
        if info and not s.get("timer_end"):
            member.types(Action.CLEAR, CLEAR + idle_key, None, f"read the {info[0]} after the context reset")
        elif not info and phase != "saving":
            member.types(Action.SAVE, SAVE + idle_key, None, "save a handoff before the idle context expires")
    return True


def recover(member, flow, item):
    alert(member, item)
    db, who, s, now = member.db, member.who, member.s, member.now
    if member.pending_stop(db, who)[0]:
        return False
    if screen_idle(s) and member.context.can_type(member.cfg["members"][who]):
        key = recovery_key(db, who, item)
        if key and flow.rotation_source(db, who, s, now):
            member.types(Action.CLEAR, key, None, "verify a reset using the new handoff")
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
    task = running(db, who) or side_running(db, who) or member.ready_task()
    if not task:
        return False
    key = ready_assignment.key(db, who, task["id"], resume_prefix(item) + str(task["id"]))
    return member.types(Action.NEXT, key, task["id"], "continue from the saved context")
