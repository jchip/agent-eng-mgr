"""Evidence for a managed Codex report clear whose sender couldn't verify the result."""
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices
from store.state import value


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


def eligible(db, who, item, s, now):
    """Require the original, unconsumed notice and no intervening work or commands."""
    at = item.get("claimed", item["at"])
    n = loop_notices.by_key(db, item["key"])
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
