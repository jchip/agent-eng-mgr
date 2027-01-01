"""Evidence for a managed Codex report clear whose sender couldn't verify the result."""
from agents.claude_probe import process_started_at
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices
from store.state import value


RECHECK = 60        # how long a saved context may be unreadable before it counts as changed


def unproven(m, s, item):
    """After a gap, whether this reading fails to show the original pane, process and thread."""
    process = s.get("_rotation_process")
    return "unsure" in item and (item.get("pane") != m.get("pane") or not process or process[:4] != item.get("process")
                                 or s.get("session") != item.get("session"))


def changed(m, s, item):
    """Whether a planned action of a saved or blocked context has lost its target."""
    phase = item.get("phase")
    if phase in ("saving", "blocked") and item.get("session") and item["session"] != s.get("session"):
        return True
    return phase == "saving" and unproven(m, s, item)


def recheck(member, item, begin, fresh):
    """For a saved context: None goes on, True waits for missing evidence, False stops."""
    db, who, s, now = member.db, member.who, member.s, member.now
    m, process = member.cfg["members"][who], s.get("_rotation_process")
    lost = begin is None or bool(item.get("session") and not s.get("session"))
    if m.get("agent") != "codex":
        return False if lost else None
    if not lost and "unsure" not in item:
        return None
    first = item.get("unsure", now)
    seen = {**item, "unsure": first}
    if item.get("pane") != m.get("pane") or (process and item.get("process") not in (None, process[:4])):
        return False
    missing = fresh is None or unproven(m, s, seen)
    if now >= first + RECHECK and (missing or not item.get("matched")):
        return False
    if not missing and begin is None:
        return False
    value(db, "idle_rotation", {**value(db, "idle_rotation"), who: seen if missing else {**seen, "matched": True}})
    return True if missing else None


def pending(item, agent):
    info = item.get("info") or []
    return (item.get("phase") in ("clearing", "blocked") and (item.get("key") or "").startswith("idle-clear ")
            and len(info) == 2 and info[0] == "report"
            and item.get("agent", agent) == "codex")


def original(db, who, item, attempt):
    """A missing footer at claim time doesn't supersede earlier evidence from the same pane."""
    attempt.update(agent="codex", claimed=attempt["at"])
    if (item.get("pane", attempt["pane"]) != attempt["pane"]
            or (attempt["process"] and item.get("process") not in (None, attempt["process"]))):
        return
    history = (value(db, "session_work") or {}).get("members", {}).get(who, {})
    if (not attempt["session"] and history.get("agent") == "codex"
            and item.get("epoch", 0) < history.get("seen", 0) <= attempt["at"]):
        attempt["session"] = history.get("session")
    if item.get("agent") == "codex":
        attempt["session"] = attempt["session"] or item.get("session")
        attempt["process"] = attempt["process"] or item.get("process")


def observed(m, s, item):
    """Keep a process seen before a gap, including when the thread hasn't appeared yet."""
    process = s.get("_rotation_process")
    if (m.get("agent") == "codex" and item.get("phase") in (None, "cleared") and (process or s.get("session"))
            and item.get("pane", m.get("pane")) == m.get("pane")):
        return dict(item, agent="codex", pane=m.get("pane"), process=process or item.get("process"),
                    session=item.get("session") or s.get("session"))
    return item


def preserve_legacy(db, states, saved, now):
    """Pin the old loop's first sighting before this round dates or replaces that session."""
    rotations = value(db, "idle_rotation") or {}
    for who, item in rotations.items():
        if (who not in states or "claimed" in item or item.get("phase") != "blocked"
                or item.get("why") != "the reset command did not verify a context reset"
                or item.get("session") or item.get("process") or not pending(item, states[who].get("agent"))):
            continue
        process = states[who].get("_rotation_process")
        if "legacy_thread" in item:
            if item["legacy_thread"] and process and not item.get("legacy_process"):
                item["legacy_process"] = process
                value(db, "idle_rotation", rotations)
            continue
        prior = saved["members"].get(who, {})
        old = (value(db, "states") or {}).get(who, {})
        notice = loop_notices.by_key(db, item["key"])
        sid = prior.get("session")
        start, seen = prior.get("start") or 0, prior.get("seen", 0)
        valid = (notice and sid and prior.get("agent") == "codex" and item["at"] < seen <= now
                 and (prior.get("work") or 0) < notice["at"] and sid not in saved["worked"]
                 and old.get("session") in (None, sid) and not old.get("user_prompt") and not prior.get("prompted"))
        if prior.get("known") is True:
            # An earlier observer may already have dated this exact blank thread.
            valid = (valid and prior.get("prompted") is False and type(prior.get("work")) in (int, float)
                     and notice["at"] < start < item["at"] and start == prior.get("floor") == old.get("_codex_start")
                     and old.get("session_started_at") in (None, start) and not old.get("timer_end")
                     and old.get("agent") == "codex" and old.get("session") == sid and old.get("_rotation_process")
                     and old.get("state") == "idle" and not old.get("draft") and not old.get("dialog"))
            item["legacy_start"] = start
        else:
            valid = valid and prior.get("known") is False and item["at"] < start <= seen
        item["legacy_thread"] = sid if valid else None
        item["legacy_process"] = old.get("_rotation_process") or process
        value(db, "idle_rotation", rotations)


def _during_send(item, s, notice_at):
    """Only a verified native startup in the original, long-lived process can predate a legacy block."""
    start = s.get("_codex_start")
    process = s.get("_rotation_process")
    if (not item.get("legacy_thread") or item["legacy_thread"] != s.get("session")
            or type(start) not in (int, float) or not notice_at < start < item["at"]
            or item.get("legacy_start", start) != start or s.get("session_started_at") not in (None, start)
            or not process or item.get("legacy_process") != process):
        return False
    try:
        pid, birth = process
        return (type(pid) is int and pid > 0 and isinstance(birth, list) and len(birth) == 2
                and 0 < process_started_at(birth) < notice_at)
    except (OSError, ValueError, TypeError, OverflowError, StopIteration):
        return False


def eligible(db, who, item, s, now):
    """Require the original, unconsumed notice and no intervening work or commands."""
    at = item.get("claimed", item["at"])
    n = loop_notices.by_key(db, item["key"])
    if n and "claimed" not in item and _during_send(item, s, n["at"]):
        at = n["at"]
    if (not n or n["member"] != who or n["types"] != Action.CLEAR or n["typed"] is not None
            or not item["key"].startswith(f"idle-clear {who} ") or not item.get("file_identity")
            or not item.get("pane") or not n["at"] <= at < now or s.get("agent") != "codex"
            or not s.get("session") or s.get("timer_end") or s["session"] == item.get("session")
            or (s.get("asked") or 0) > at or (s.get("wrote") or 0) > at
            or (value(db, "busy_after_idle") or {}).get(who, 0) > at
            or loop_activity.latest_member_work(db, who) > at
            or (value(db, "saved") or {}).get(who, {}).get("at", 0) > at
            or loop_notices.latest_typed(db, who, Action.NEXT, Action.CLEAR, Action.RESTART, Action.SAVE) >= at):
        return False
    started = s.get("_codex_start", s.get("session_started_at"))
    if started is None:
        return bool(item.get("session"))
    return type(started) in (int, float) and at < started <= now
