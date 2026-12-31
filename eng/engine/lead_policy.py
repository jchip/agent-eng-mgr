"""Lead wake checks that do not depend on team settings or database access."""


_UNPROBED = object()
JOIN = 90                       # what comes so soon after a wake joins the next one


def waiter_alive(heartbeat, now, timeout, process_alive):
    at = heartbeat.get("at")
    if not isinstance(at, (int, float)):
        return False
    ttl = max(timeout, (heartbeat.get("every") or 5) * 4)
    return -5 <= now - at <= ttl and process_alive(heartbeat.get("pid"))


def joins(state, now):
    """True shortly after a wake. Its time outlives reading the notices and a restart."""
    at = state.get("woke_at")
    return at is not None and 0 <= now - at < JOIN


def retry_due(state, now, first_gap, later_gap):
    if joins(state, now):
        return False
    tries = state.get("tries") or 0
    if tries == 0:
        return True
    gap = first_gap if tries == 1 else later_gap
    return now - (state.get("last_at") or 0) >= gap


def reset_attempts(state):
    if not any(state.get(k) for k in ("tries", "last_at", "blocked_since", "blocked_why")):
        return False
    state.update(tries=0, last_at=0, blocked_since=0, blocked_why="")
    return True


def pane_obstacle(pane, info, members, expected_session=_UNPROBED):
    if info.get("state") == "gone":
        return f"lead pane {pane} is gone"
    if info.get("state") == "waiting":
        return f"lead pane {pane} has an open dialog"
    if expected_session is not _UNPROBED and (not info.get("session") or info["session"] != expected_session):
        return f"lead session in {pane} changed"
    if any(step["name"] in members for step in info.get("_continuation", [])):
        return f"pane {pane} has a member session"
    if info.get("name") and info["name"] in members:
        return f"pane {pane} has {info['name']}'s session"
    return ""
