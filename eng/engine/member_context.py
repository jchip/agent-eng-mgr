"""Member context, saved handoffs and evidence that a clear completed."""
import os

from domain.team import called
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices, loop_tasks
from store.db import note, put
from store.machines import MachineRepo
from store.queue import last_task
from store.state import value


def answer_started(db, task, who):
    """True when the last start of this task was made by an answer (eng.answer marks it), and for this member."""
    last = loop_activity.latest_start_entry(db, task)
    return bool(last and last["act"] == "answer started" and last["who"] == who)


def group_cache_ttl(cfg, who):
    """Cache time in seconds for who's group from config, or None."""
    g = cfg["members"][who]["group"]
    mins_val = cfg.get("limits", {}).get("cache_minutes", {}).get(g)
    return mins_val * 60 if mins_val is not None else None


def group_idle_limit(cfg, who, default):
    """Idle context token limit for who's group from config, or default 50k."""
    g = cfg["members"][who]["group"]
    return cfg.get("limits", {}).get("idle_context", {}).get(g, default)


def cache_left(cfg, who, s, now):
    """Seconds until this member's cache ends, or None when unknown."""
    ttl = group_cache_ttl(cfg, who)
    pts = []
    if s.get("cache_ends") is not None:
        pts.append(s["cache_ends"])
    if ttl is not None and s.get("since") is not None:
        pts.append(s["since"] + ttl)
    return min(pts) - now if pts else None


def external_clear_blocked(m, s):
    """True when an external member still has a timer or running command, so /clear must not run."""
    return bool(m.get("state") and (s.get("state") == "shell" or s.get("timer_end") is not None))


def direct_clear_report(db, who, s, now, settle):
    """Report file path when this member may be cleared directly without a save, else None.
    Requires: last task ended with DONE, GREEN or GO; not handed back; report file exists, is not empty,
    was written after the task started; no /clear since that report; no untasked work since that report."""
    last = last_task(db, who)
    if last is None:
        return None
    start_at = loop_activity.member_start_including_answers(db, last, who)
    if start_at is None:
        return None
    if loop_activity.handed_back_since(db, last, who, start_at):
        return None
    rep = loop_activity.latest_member_report(db, last, who, start_at)
    if not rep or rep["state"] not in ("DONE", "GREEN", "GO", "WAIT") or not rep["file"]:
        return None
    cleared = loop_notices.latest_typed(db, who, Action.CLEAR.value, Action.RESTART.value)
    if cleared >= rep["at"]:
        return None
    try:
        st = os.stat(rep["file"])
    except OSError:
        return None
    if not os.path.isfile(rep["file"]) or st.st_size <= 0 or st.st_mtime < start_at:
        return None
    if s.get("asked") is not None and s["asked"] > rep["at"]:
        return None
    settle_from = max(rep["at"], _end_wait_at(db, who, rep["at"]))
    if s.get("since") is not None and s["since"] > settle_from + settle:
        return None
    if (value(db, "busy_after_idle") or {}).get(who, 0) > rep["at"]:
        return None
    return rep["file"]


def keeps_context(db, cfg, who, misfit):
    """Reason why this free member keeps its context until 10 min before cache ends, or None."""
    last = last_task(db, who)
    if last is None:
        return None
    for c in loop_tasks.follow_ups(db, last):
        if misfit(db, cfg, c, who) is None:
            return f"task {c['id']} continues task {last}"
    if loop_tasks.owner(db, last) == who:
        look_id = loop_tasks.context_reviews(db, last)
        if look_id:
            return f"task {last} waits for look {look_id[0]}"
    return None


def _end_wait_at(db, who, after):
    if db is None or who is None:
        return 0
    return loop_notices.latest_typed_since(db, who, Action.END_WAIT.value, after)


def _asked_after_save(saved, s, now, db=None, who=None):
    if "session" in s or "asked" in s:
        if saved["at"] <= s.get("asked", now):
            return True
    if db is not None and who is not None and (value(db, "busy_after_idle") or {}).get(who, 0) > saved["at"]:
        return True
    return False


def save_problem(db, who, saved, s, now, settle, later):
    """Reason why a saved handoff cannot be used to clear (missing, empty, or stale), or None."""
    if not saved or (saved.get("session") and saved["session"] != s.get("session")):
        return None
    if _asked_after_save(saved, s, now, db, who):
        return None
    settle_from = max(saved["at"], _end_wait_at(db, who, saved["at"]))
    if s["since"] > settle_from + settle:
        last_clear = loop_notices.latest_typed(db, who, Action.CLEAR.value, Action.RESTART.value)
        last_save = loop_notices.latest_typed(db, who, Action.SAVE.value)
        if last_save > last_clear and saved["at"] >= last_save:
            return "handoff is stale (member kept working after save)"
        return None
    path = saved.get("file", "")
    try:
        st = os.stat(path)
    except OSError:
        return f"handoff file is missing: {path}"
    if not os.path.isfile(path) or st.st_size <= 0:
        return f"handoff file is empty: {path}"
    if saved["at"] - st.st_mtime > later:
        return f"handoff file is stale: {path}"
    return None


def may_clear(saved, s, now, db, who, settle, later):
    """True only when this session saved a fresh, non-empty handoff, nobody asked it anything since, and it went idle soon after."""
    if not saved or (saved.get("session") and saved["session"] != s.get("session")):
        return False
    settle_from = max(saved["at"], _end_wait_at(db, who, saved["at"]))
    if _asked_after_save(saved, s, now, db, who) or s["since"] > settle_from + settle:
        return False
    path = saved.get("file", "")
    try:
        st = os.stat(path)
    except OSError:
        return False
    return os.path.isfile(path) and st.st_size > 0 and saved["at"] - st.st_mtime <= later


def _defer_task(db, who, tid, timer_end, state_file, now, drop_until, hm):
    """Moves a member's running task back to READY with not_before=timer_end after a verified clear/restart."""
    drop_until(db, tid)
    MachineRepo(db).release(tid)
    put(db, tid, state="READY", member=None, due=None, not_before=timer_end)
    deferred = dict(value(db, "deferred") or {})
    deferred[str(tid)] = {"file": state_file, "prefer": who, "at": now}
    value(db, "deferred", deferred)
    note(db, "eng", tid, f"later until {hm(timer_end)}: {state_file}")


def _emit_clear(db, cfg, who, s, episode, reason, direct, tell, types_fn):
    """Emits Action.CLEAR.value, or for an external member with an active timer/command: Action.RESTART.value, Action.END_WAIT.value (once), or NOW notice."""
    m = cfg["members"][who]
    if external_clear_blocked(m, s):
        if m.get("restart"):
            key = f"restart-direct {episode}" if direct else f"restart {episode}"
            return types_fn(Action.RESTART.value, key, None, f"restart to clear ({reason})", allow_shell=True)
        ew_key = f"end-wait {episode}"
        asked_ew = loop_notices.was_typed(db, ew_key)
        if m.get("answer_send") and not asked_ew:
            return types_fn(Action.END_WAIT.value, ew_key, None, "end timer or running command before clear", allow_shell=True)
        tell("NOW", f"clear-blocked {episode}", who, None,
             f"cannot clear {called(cfg, who)}: timer or running command is still active")
        return True
    key = f"clear-direct {episode}" if direct else f"clear {episode}"
    return types_fn(Action.CLEAR.value, key, None, reason)


def measured_context(s):
    if s and s["state"] in ("idle", "busy", "shell", "waiting") and not s.get("context_unknown"):
        return s.get("used")


def record_clear_context(db, n, used):
    if used is None:
        return
    clears = value(db, "clear_contexts") or {}
    who = n["member"]
    clears[who] = {**clears.get(who, {}), "typed": n["typed"], "used": used}
    value(db, "clear_contexts", clears)


def observe_clear_contexts(db, states):
    clears = value(db, "clear_contexts") or {}
    changed = False
    for who, clear in clears.items():
        used = measured_context(states.get(who))
        if clear["typed"] > clear.get("confirmed", 0) and used is not None and used < clear["used"]:
            clear["confirmed"] = clear["typed"]
            changed = True
    if changed:
        value(db, "clear_contexts", clears)


def clear_completed(db, n):
    who, typed = n["member"], n["typed"]
    clear = (value(db, "clear_contexts") or {}).get(who, {})
    return clear.get("confirmed", 0) >= typed or loop_activity.member_started_after(db, who, typed)
