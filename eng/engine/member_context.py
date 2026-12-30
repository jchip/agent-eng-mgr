"""Member context, saved handoffs and evidence that a clear completed."""
import os

from domain.clock import mins
from domain.idle_cache import cache_left, group_cache_ttl, group_idle_limit
from domain.team import called
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices, loop_tasks
from store.db import note, put
from store.machines import MachineRepo
from store.queue import last_task
from store.state import value
from . import ready_assignment
from .session_activity import fresh


def answer_started(db, task, who):
    """Whether this member has an answer for the current run."""
    return bool(loop_activity.answer_for(db, task, who))


def external_clear_blocked(m, s):
    """True when an external member still has a timer or running command, so /clear must not run."""
    return bool(m.get("state") and (s.get("state") == "shell" or s.get("timer_end") is not None))


def direct_clear_report(db, who, s, now, settle, *, managed=False, since=0):
    """Report file path when this member may be cleared directly without a save, else None.
    Requires: last task ended with DONE, GREEN or GO; not handed back; report file exists, is not empty,
    was written after the task started; no /clear since that report; no untasked work since that report."""
    last = last_task(db, who, include_side=managed)
    if last is None:
        return None
    start_at = loop_activity.member_start_including_answers(db, last, who)
    if start_at is None:
        return None
    if loop_activity.handed_back_since(db, last, who, start_at):
        return None
    rep = loop_activity.latest_member_report(db, last, who, start_at)
    kinds = ("DONE", "GO") if managed else ("DONE", "GREEN", "GO", "WAIT")
    if not rep or rep["state"] not in kinds or not rep["file"] or rep["at"] < since:
        return None
    cleared = loop_notices.latest_typed(db, who, Action.CLEAR.value, Action.RESTART.value)
    if cleared >= rep["at"]:
        return None
    try:
        st = os.stat(rep["file"])
    except OSError:
        return None
    if not os.path.isfile(rep["file"]) or st.st_size <= 0 or st.st_mtime < max(start_at, since):
        return None
    if s.get("asked") is not None and s["asked"] > rep["at"]:
        return None
    if managed and loop_notices.latest_typed(db, who, Action.NEXT) > rep["at"]:
        return None
    settle_from = max(rep["at"], _end_wait_at(db, who, rep["at"]))
    if s.get("since") is not None and s["since"] > settle_from + settle and not (managed and s.get("idle_since_estimated")):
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
    if "asked" in s or ("session" in s and not s.get("agent")):      # a pane reader cannot date a prompt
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


def _clear_process(db, who):
    identity = (value(db, "claude_models") or {}).get(who, {}).get("identity")
    return identity[:4] if identity else None


def record_clear_context(db, n):
    clears = value(db, "clear_contexts") or {}
    who = n["member"]
    state = (value(db, "states") or {}).get(who, {})
    clears[who] = dict(typed=n["typed"], session=state.get("session"), process=_clear_process(db, who))
    value(db, "clear_contexts", clears)


def observe_clear_contexts(db, states):
    clears = value(db, "clear_contexts") or {}
    changed = False
    for who, clear in clears.items():
        s = states.get(who) or {}
        if (clear["typed"] > clear.get("confirmed", 0) and clear.get("session") and s.get("session")
                and s["session"] != clear["session"] and s.get("state") == "idle"
                and not s.get("draft") and not s.get("dialog")
                and (not clear.get("process") or clear["process"] == _clear_process(db, who))
                and fresh(db, who, s) is True):
            clear["confirmed"] = clear["typed"]
            changed = True
    if changed:
        value(db, "clear_contexts", clears)


def clear_completed(db, n):
    who, typed = n["member"], n["typed"]
    clear = (value(db, "clear_contexts") or {}).get(who, {})
    return clear.get("confirmed", 0) >= typed


def clear_progressed(db, n):
    """A later task start is enough to suppress the stale delivery warning."""
    return clear_completed(db, n) or loop_activity.member_started_after(db, n["member"], n["typed"])


def manage_context(member, has_task, mine_u, until_ended):
    db, cfg, who, s, now, tell = member.db, member.cfg, member.who, member.s, member.now, member.tell
    if fresh(db, who, s):
        return False
    state, used, idle, m = s["state"], s["used"], now - s["since"], cfg["members"][who]
    episode, types = member.episode, member.types
    clearing = compacting = False
    limit, grp_limit = m.get("context"), member.context.idle_limit(cfg, who)
    ttl, ends = group_cache_ttl(cfg, who), cache_left(cfg, who, s, now)
    saved = (value(db, "saved") or {}).get(who)
    fitting = None if (has_task or state != "idle") else member.pick(db, cfg, who, handouts=False)[0]
    ready = member.ready_task() if not has_task and state == "idle" and idle >= member.timing.remind and not m.get("send") else None
    if ready:
        choice = (value(db, ready_assignment.KEY) or {}).get(who)
        cleared = (value(db, "clear_contexts") or {}).get(who, {})
        if choice and cleared.get("typed", -1) >= choice["at"] and cleared.get("session") == s.get("session"):
            return True  # wait for the reset to become visible before sending another command
    ckey = f"compact {who} {int(s.get('cache_ends', 0))} {s.get('session', '')}"

    def clear_or_save(reason, force_save=False, task=None):
        def prepare(what, key, _, text, **options):
            return types(what, ready_assignment.key(db, who, task, key), task, text, **options)

        rep_file = None if force_save else member.context.report(db, who, s, now)
        if rep_file:
            return member.context.emit(db, cfg, who, s, episode, f"no save, report is there ({reason})", True, tell, prepare)
        return prepare(Action.SAVE.value, f"save {episode}", None, f"{reason} (save first)")

    bad_save = member.context.problem(db, who, saved, s, now)
    if bad_save:
        tell("NOW", f"save-bad {who} {int(saved['at'])}", who, None, f"cannot clear: {bad_save}")
        clearing = True
    elif member.context.allowed(saved, s, now, db, who):
        clearing = member.context.emit(db, cfg, who, s, episode, f"after save: handoff saved {saved['file']}", False, tell, types)
    elif not m.get("state") and has_task and used >= member.timing.worth and ends is not None and 0 < ends <= member.timing.cache_ends:
        if not m.get("send") and not until_ended and not loop_notices.was_typed(db, ckey):
            compacting = types(Action.COMPACT.value, ckey, has_task["id"], f"its cache ends in {mins(ends)} with {used // 1000}k context")
    elif not m.get("state") and not mine_u and limit and used >= limit and idle >= member.timing.remind:
        clearing = clear_or_save(f"idle with {used // 1000}k context, its limit is {limit // 1000}k", force_save=bool(has_task))
    elif ready and used >= member.timing.worth and not member.continues_work(db, ready, who):
        clearing = clear_or_save(f"idle with {used // 1000}k context, task {ready['id']} is new work", task=ready["id"])
    elif not has_task and state == "idle" and fitting is None and used >= grp_limit:
        clearing = _idle_context(member, idle, ttl, ends, clear_or_save)
    elif not m.get("state") and not has_task and state == "shell" and used >= member.timing.worth and ends is not None and 0 < ends <= member.timing.cache_ends:
        clearing = types(Action.SAVE.value, f"save {episode}", None, f"its cache ends in {mins(ends)} with {used // 1000}k context (save first)")
    return clearing or compacting


def _idle_context(member, idle, ttl, ends, clear_or_save):
    db, cfg, who, used = member.db, member.cfg, member.who, member.s["used"]
    hold_why = member.context.keep(db, cfg, who)
    if hold_why:
        if ends is not None and 0 < ends <= member.timing.cache_ends:
            return clear_or_save(f"its cache ends in {mins(ends)} with {used // 1000}k context ({hold_why})", force_save=True)
        return False
    idle_ok, _ = member.context.idle_ok(db, cfg, member.now)
    if who in idle_ok:
        why = f"idle-ok, {used // 1000}k context"
    elif ttl is not None and ttl < member.timing.idle_clear:
        why = f"cache {mins(ttl)}, {used // 1000}k context"
    elif ends is not None and 0 < ends <= member.timing.cache_ends:
        why = f"its cache ends in {mins(ends)} with {used // 1000}k context"
    elif idle >= member.timing.idle_clear:
        why = f"idle {mins(idle)} with {used // 1000}k context"
    else:
        return False
    return clear_or_save(why)
