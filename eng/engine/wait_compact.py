"""Keep one cache-aware compact available during an active member wait."""

from dataclasses import dataclass
from math import nextafter

from domain.assistants import member as assistant
from domain.idle_cache import WAIT_COMPACT as PREFIX, assess, compact_gap, group_cache_ttl
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices, loop_tasks, wait_compact as waits
from store.queue import running, side_running
from store.state import value
from .session_activity import fresh

STATE = "wait_compact"
QUIET = ("idle", "waiting")
DEADLINE = "no fresh handoff before the idle context deadline"
COUNTS = ("context_used_tokens", "context_input_tokens", "context_output_tokens")
CONTEXT = ("session", "session_started_at", "asked", "wrote", "used", "context_left", "context_unknown", *COUNTS)


@dataclass(frozen=True)
class Wait:
    task: int
    identity: str
    at: float
    end: float = None
    declared: bool = False


def _member(cfg, who):
    m = cfg["members"].get(who)
    if not m or m.get("out") or who in cfg.get("meta", {}).get("lead", ()):
        return None
    if assistant(m).external:
        return m if m.get("manage_context") and m.get("send") and m.get("answer_send") else None
    return m if not (m.get("state") or m.get("send")) else None


def _wait(db, cfg, who, s, now):
    task = side_running(db, who) or running(db, who)
    if not task:
        row = waits.declared(db, who, now)
        if row and loop_activity.latest_start(db, row["task"], include_answer=True) <= row["at"]:
            return Wait(row["task"], f"report {row['id']}", row["at"], row["not_before"] if row["state"] == "WAIT" else None, True)
        row = waits.marked(db, who)
        if row and loop_activity.latest_start(db, row["task"], include_answer=True) <= row["at"]:
            return Wait(row["task"], f"marked {row['id']}", row["at"], declared=True)
        return None
    no = task["id"]
    start = loop_activity.latest_start_entry(db, no)
    at = loop_activity.latest_start(db, no, include_answer=True) or task["changed"]
    if until := (value(db, "untils") or {}).get(str(no)):
        if until["member"] == who and at <= until["at"] and not until.get("ended") and now < until["by"]:
            return Wait(no, f"until {no} {until['id']} {until['at']}", until["at"], until["by"], declared=True)
        return None
    if s.get("timer_end") or loop_activity.completed_report(db, no, who, at):
        return None
    allowed = (value(db, "idle_ok") or {}).get(who, {})
    run = f"{no} {start['id'] if start else at}"
    if allowed.get("until", 0) > now:       # an extension continues the same wait
        return Wait(no, f"idle-ok {run}", max(at, allowed["since"]), allowed["until"])
    m = cfg["members"][who]
    if m.get("manage_context") and not assistant(m).external and s.get("session"):
        identity = f"command {run} {at} {s['session']}"
        if s.get("state") == "shell" and s.get("since") is not None:
            busy = (value(db, "busy_after_idle") or {}).get(who, 0)
            if not max(at, busy) <= s["since"] <= now:
                return None
            return Wait(no, identity, s["since"])
        item = (value(db, STATE) or {}).get(who, {})
        if (s.get("state") == "idle" and item.get("identity") == identity and "command" in item
                and _work(db, who, s, prompt_only=True) <= item["since"]
                and _work(db, who, s) <= item["work"] and not _new_idle(s, item)):
            return Wait(no, identity, item["command"])
    wait = Wait(no, f"observed {run}", at)
    return wait if _seen_waiting(db, who, s, wait) else None


def _compact_in_progress(db, who, wait, item):
    if item.get("settled"):
        return False
    sent = loop_notices.typed_at(db, _key(who, wait, item["since"]))
    return (sent is not None and loop_notices.latest_work_prompt(db, who) <= sent
            and loop_activity.latest_member_work(db, who) <= sent)


def _seen_waiting(db, who, s, wait):
    """Idle alone is ordinary work. It is a wait only right after the screen itself waited, until the work goes on."""
    if s.get("state") == "waiting":
        return True
    item = (value(db, STATE) or {}).get(who, {})
    if "since" not in item or item["identity"] != wait.identity or item.get("session") not in (None, s.get("session")):
        return False
    if s.get("state") in ("idle", "busy") and _compact_in_progress(db, who, wait, item):
        return True
    return s.get("state") == "idle" and not _new_idle(s, item) and _work(db, who, s) <= item["work"]


def timing(cfg, who, s, since, ceiling=None):
    """Return the compact threshold and cache deadline, in wall-clock seconds."""
    profile = assistant(cfg["members"][who])
    limit = group_cache_ttl(cfg, who)
    ttl = limit or profile.cache_seconds or (300 if profile.name == "agy" else 3600)
    if profile.name == "agy":
        ttl = min(ttl, 300)
    end = since + ttl
    for bound in (s.get("cache_ends"), ceiling):
        if type(bound) in (float, int) and -float("inf") < bound < float("inf"):
            end = min(end, bound)
    span = end - since
    delay = 180 if profile.name == "agy" and span == 300 else span * .75
    return since + delay, end


def _key(who, wait, since=None):
    return PREFIX + who + " " + (wait.identity if wait.declared else f"{wait.identity} {since}")


def _work(db, who, s, *, prompt_only=False):
    prompt = max(s.get("asked") or 0, loop_notices.latest_work_prompt(db, who))
    return prompt if prompt_only else max(prompt, s.get("wrote") or 0)


def _begin(db, who, s, now, wait, previous):
    busy = max(previous.get("busy", 0), (value(db, "busy_after_idle") or {}).get(who, 0))
    since = s.get("since")
    if s.get("idle_since_estimated") or since is None or not 0 < since <= now:
        allowed = (value(db, "idle_ok") or {}).get(who, {})
        since = allowed["since"] if allowed.get("until", 0) > now else now
    if wait.declared and busy <= wait.at and _work(db, who, s) <= wait.at:
        return wait.at
    return max(wait.at, min(now, max(since, busy, _work(db, who, s))))


def _observation(db, who, s, now, wait, previous):
    if not wait:
        return None
    session, state = s.get("session"), s.get("state")
    if previous.get("identity") != wait.identity or (session and previous.get("session") != session):
        previous = {}
    work = _work(db, who, s)
    idle_at = _idle_at(s)
    if wait.identity.startswith("command "):
        if state == "idle":
            return previous if _stale_idle(s, previous, now) else {**previous, "idle_at": idle_at}
        # Transcript maintenance advances the input guard without restarting the command clock.
        prompt = _work(db, who, s, prompt_only=True)
        if previous.get("command") == wait.at and prompt <= previous["since"]:
            return {**previous, "last_shell": now, "idle_at": None, "work": max(work, previous["work"])}
        return dict(identity=wait.identity, session=session, work=work, command=wait.at,
                    last_shell=now, since=max(wait.at, prompt))
    observing = state in QUIET or (state == "shell" and wait.identity.startswith("until "))
    if "since" in previous:
        if state in (*QUIET, "busy") and _compact_in_progress(db, who, wait, previous):
            # The first busy/idle cycle after our own compact may change the session's activity clock.
            return {**previous, "compacting": state == "busy",
                    "idle_at": idle_at, "work": work,
                    "settled": state in QUIET and (_new_idle(s, previous) or bool(previous.get("compacting")))}
        if observing and work <= previous["work"]:
            return {**previous, "idle_at": idle_at}
    item = dict(identity=wait.identity, session=session, work=work, idle_at=idle_at)
    if observing:
        return {**item, "since": _begin(db, who, s, now, wait, previous)}
    if state in ("busy", "shell"):
        return {**item, "busy": now}


def _stale_idle(s, item, now):
    since = s.get("since")
    return ("command" in item and s.get("state") == "idle"
            and (s.get("idle_since_estimated") or since is None or not item["last_shell"] <= since <= now))


def _context(s):
    return [s.get(field) for field in CONTEXT]


def _idle_at(s):
    return s.get("since") if _screen(s) and not s.get("idle_since_estimated") else None


def _new_idle(s, item):
    at, previous = _idle_at(s), item.get("idle_at")
    return at is not None and previous is not None and at > previous


def _screen(s, state="idle"):
    blocked = ("draft", "dialog", "copy_mode", "timer_end", "hook_state")
    return (s.get("state") == state and not any(s.get(k) for k in blocked)
            and (s.get("quota") is None or s["quota"] >= 1))


def _nonempty(s):
    left = s.get("context_left")
    return ((not s.get("context_unknown") and (s.get("used") or 0) > 0)
            or (type(left) is int and 0 <= left < 100)
            or any((s.get(k) or 0) > 0 for k in COUNTS))


def _priority(db, who, s):
    from .member_context import checkpoint_wanted

    if (loop_tasks.member_stopped(db, who) or checkpoint_wanted(db, who, s)
            or (value(db, "timed_wakes") or {}).get(who)
            or (value(db, "ready_assignments") or {}).get(who)
            or any(r.get("member") == who for r in (value(db, "reservations") or {}).values())
            or any(u["member"] == who and u.get("ended") for u in (value(db, "untils") or {}).values())):
        return True
    return any(task and (answer := loop_activity.answer_for(db, task["id"], who)) and not answer["read"]
               for task in (running(db, who), side_running(db, who)))


def _eligible(db, cfg, who, s, now, wait, item):
    if (not wait or item.get("identity") != wait.identity or not _screen(s) or not _nonempty(s) or _stale_idle(s, item, now)
            or item.get("session") != s.get("session") or _work(db, who, s) > item["work"]
            or not (s.get("session") or assistant(cfg["members"][who]).external)):
        return False
    due, end = timing(cfg, who, s, item["since"], item.get("deadline"))
    late = wait.declared and cfg["members"][who].get("agent") == "agy"
    # New settings can forget that this session worked. The wait and a measured context still show it.
    used = fresh(db, who, s) in ((False, None) if late else (False,))
    return (due <= now and (now < end or late) and (wait.end is None or now < wait.end)
            and not _skip(db, who, wait.task) and used and not _priority(db, who, s)
            and not loop_notices.was_typed(db, _key(who, wait, item["since"])) and not _shell_compacted(db, who, wait))


def _shell_compacted(db, who, wait):
    return wait.identity.startswith("until ") and bool(loop_notices.last_task_delivery(
        db, who, Action.COMPACT, wait.task, nextafter(wait.at, -float("inf")), skip_next=False))


def _skip(db, who, task):
    from .wait_preference import skip

    return skip(db, who, task)


def _unnamed(cfg, who):
    """Managed through its own commands, but its settings don't say which assistant it is."""
    m = cfg["members"].get(who, {})
    return bool("agent" not in m and m.get("manage_context") and m.get("send") and m.get("answer_send") and not m.get("out"))


def _declared(db, cfg, who, s, now):
    return bool((wait := _wait(db, cfg, who, s, now)) and wait.declared)


def releases(db, cfg, who, s, now, item):
    """A missed handoff deadline must not hold back the end of a declared wait. No reset was sent, so nothing is unverified."""
    return item.get("why") == DEADLINE and (cfg["members"][who].get("agent") == "agy" or _unnamed(cfg, who)) and _declared(db, cfg, who, s, now)


def ended(db, cfg, who):
    """The result of a log wait goes to this member before any reset."""
    return ((cfg["members"][who].get("agent") == "agy" or _unnamed(cfg, who))
            and any(u["member"] == who and u.get("ended") for u in (value(db, "untils") or {}).values()))


def explain(db, cfg, who, s, now):
    """Why this declared wait gets no /compact, for status. Empty when nothing keeps it back."""
    wait = _wait(db, cfg, who, s, now)
    if not wait or not wait.declared:
        return ""
    if gap := compact_gap(cfg["members"][who]):
        return f" AEM can't compact it during this wait: {gap}."
    return " It asked for no compact during this wait." if _skip(db, who, wait.task) else ""


def protected(db, cfg, who, s, now):
    """Keep automatic context resets away from a live wait, even when opted out."""
    if not (m := _member(cfg, who)):
        return _unnamed(cfg, who) and _declared(db, cfg, who, s, now)
    wait = _wait(db, cfg, who, s, now)
    if s.get("state") == "shell" and not m.get("manage_context"):
        if running(db, who) and side_running(db, who) and any(
                u["member"] == who and not u.get("ended") and now < u["by"] for u in (value(db, "untils") or {}).values()):
            return True  # The old command targets the main task, which may not own this wait.
        if wait and wait.identity.startswith("until "):
            # Native log waits in a shell still use the existing guarded compact command.
            return (_skip(db, who, wait.task) or _shell_compacted(db, who, wait)
                    or loop_notices.was_typed(db, _key(who, wait)) or _priority(db, who, s) or not _screen(s, "shell"))
    return bool(wait and (wait.declared or s.get("state") in QUIET))


def permits(db, cfg, who, s, now, key):
    """Fence the fixed action with the durable wait and the current screen evidence."""
    if not _member(cfg, who):
        return False
    item = (value(db, STATE) or {}).get(who, {})
    if "since" not in item or item.get("context") != _context(s):
        return False
    if (s.get("since") is not None and item.get("screen_since") not in (None, s["since"])
            or (value(db, "busy_after_idle") or {}).get(who, 0) > item["planned"]
            or loop_activity.latest_member_work(db, who) > item["planned"]):
        return False
    wait = _wait(db, cfg, who, s, now)
    return bool(wait and key == _key(who, wait, item["since"]) and _eligible(db, cfg, who, s, now, wait, item))


def _remember(db, who, item):
    records = value(db, STATE) or {}
    if item != records.get(who):
        if item is None:
            records.pop(who, None)
        else:
            records[who] = item
        value(db, STATE, records)


def observe(db, cfg, who, s, now):
    """Record the wait seen this round, without offering anything. Returns the wait and its record."""
    wait = _wait(db, cfg, who, s, now) if _member(cfg, who) else None
    item = _observation(db, who, s, now, wait, (value(db, STATE) or {}).get(who, {}))
    if item and "command" in item:
        _, end = timing(cfg, who, s, item["since"], item.get("deadline"))
        observed = end in (s.get("cache_ends"), item.get("observed_end"))
        item = {**item, "deadline": end, "observed_end": end if observed else None}
    _remember(db, who, item)
    return wait, item


def cache_risk(db, cfg, who, s, now):
    """Use the same command deadline for lead notices and status, including after shell exits."""
    item = (value(db, STATE) or {}).get(who, {})
    if "command" in item and _member(cfg, who):
        wait = _wait(db, cfg, who, s, now)
        if wait and wait.identity == item["identity"] and wait.at == item["command"]:
            key = _key(who, wait, item["since"])
            if loop_notices.was_typed(db, key):
                return None, None
            window, end = timing(cfg, who, s, item["since"], item["deadline"]), item.get("observed_end")
            # The old clock restarted on transcript writes after expiry. Only the shown age goes back.
            reset = end and wait.at < end < item["since"] and s.get("asked") is not None
            start = wait.at if reset and _work(db, who, s, prompt_only=True) <= wait.at else item["since"]
            return assess(cfg, who, s, now, command=(start, *window, end)), key
    return assess(cfg, who, s, now), None


def review(member):
    """Update timing and offer the fixed command without consuming the task."""
    db, cfg, who, s, now = member.db, member.cfg, member.who, member.s, member.now
    wait, item = observe(db, cfg, who, s, now)
    if item and _stale_idle(s, item, now):
        return True  # An idle snapshot older than the running command cannot justify a reminder either.
    plan = (item and "since" in item and _eligible(db, cfg, who, s, now, wait, item)
            and not member.pending_stop(db, who)[0] and not member.ready_task())
    if plan:
        _remember(db, who, {**item, "context": _context(s), "screen_since": _idle_at(s), "planned": now})
    return bool(plan and member.types(Action.COMPACT.value, _key(who, wait, item["since"]), None,
                                      "preserve context while waiting for task work"))
