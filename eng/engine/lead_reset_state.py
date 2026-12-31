"""Durable lead reset records and their delivery fence."""
import os
import stat

from store.state import read, value

STATE = "lead_resets"
GUARDS = "lead_reset_guards"
SAVE_AGE = 15 * 60
CLAIM_AGE = 30
STALL_AGE = 90
RETRY_LIMIT = 3
RECOVERY = ("clearing", "restoring")


def item(db, who):
    return (read(db, STATE) or {}).get(who, {})


def guard(db, who):
    return (read(db, GUARDS) or {}).get(who, {})


def put(db, key, who, record):
    value(db, key, {**(read(db, key) or {}), who: record})


def recent(record, now):
    return 0 <= now - record.get("at", float("inf")) <= SAVE_AGE


def identity(seen):
    if (seen and (seen.get("agent") in ("claude", "codex") or seen.get("reset_capable") is True)
            and seen.get("session")
            and seen.get("_model_identity") and not seen.get("_continuation")):
        # The Claude model identity contains the session name. Use its process and birth only.
        return [seen["pin"][:4], seen["agent"], seen["_model_identity"][:2], seen["session"]]


def turn(seen):
    if seen.get("reset_turn") is not None:
        return seen["reset_turn"]
    if seen["agent"] == "claude" and seen.get("asked"):
        return seen["asked"]
    if seen.get("nonempty") is False or seen.get("reset_blank") is True:
        return "blank"
    return None


def new_session(record, seen):
    current, previous = identity(seen), record.get("identity")
    if not (current and previous and current[:-1] == previous[:-1] and current[-1] != previous[-1]):
        return False
    began = seen.get("session_started_at", seen.get("_codex_start"))
    return began is None or began >= record.get("clear_at", record["at"]) - 1


def last_clear(record, observed):
    recorded = record.get("last_clear", 0)
    return recorded if recorded >= record.get("clear_at", record["at"]) else observed


def blank(seen):
    if "reset_blank" in seen:
        return seen["reset_blank"] is True
    if seen["agent"] == "claude":
        return seen.get("user_prompt") is False
    return seen.get("nonempty") is False


def handoff(path):
    """A readable regular handoff. Its identity changes even if an edit preserves size and mtime."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and os.read(fd, 1):
                return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size, info.st_ctime_ns]
        finally:
            os.close(fd)
    except OSError:
        pass
    return None


def valid_file(record):
    saved = record.get("file_identity")
    found = saved and handoff(record["file"])
    return bool(found and saved == found[:len(saved)])  # Read checkpoints saved before ctime was recorded.


def _holds_wakes(record, now):
    phase = record.get("phase")
    return (phase in RECOVERY or (record.get("manual") and phase == "saved" and recent(record, now))
            or (record.get("refresh") and phase in ("requested", "saved")))


def blocks_wakes(db, who, now):
    return _holds_wakes(item(db, who), now)


def held_owners(db, now):
    return tuple(who for who, record in (read(db, STATE) or {}).items() if _holds_wakes(record, now))


def metrics(seen):
    tokens = (seen.get("context_input_tokens") if seen["agent"] == "agy"
              else seen.get("context_used_tokens", seen.get("used") if seen["agent"] == "claude" else None))
    return dict(tokens=tokens, left=seen.get("context_left"))


def format_metrics(record):
    parts = []
    if record.get("tokens") is not None:
        parts.append(f"{record['tokens']} tokens")
    if record.get("left") is not None:
        parts.append(f"{record['left']}% left")
    return ", ".join(parts) or "context unknown"


def stalled(record, now):
    if record.get("problem"):
        return record["problem"]
    phase = record.get("phase")
    if phase in RECOVERY and now - record.get("restore_at", record.get("clear_at", record["at"])) >= STALL_AGE:
        if not valid_file(record):
            return "the saved handoff is missing or changed"
        if phase == "clearing":
            return "waiting for a verified fresh lead session"
        return "waiting for the lead to read its restore command"
    return None


def visible(db, cfg, now):
    out = {}
    for who, record in (read(db, STATE) or {}).items():
        if who in cfg["meta"]["lead"] and (record.get("manual") or record.get("refresh") or record.get("refresh_due")
                                          or record.get("phase") in (*RECOVERY, "restored")):
            out[who] = {k: record[k] for k in ("phase", "at", "clear_at", "restore_at", "before", "after") if k in record}
            if record.get("phase") == "clearing" and record.get("refresh_token"):
                out[who]["phase"] = "resumed" if record.get("refresh_started") else "relaunching"
            for key in ("before", "after"):
                if key in record:
                    out[who][key + "_text"] = format_metrics(record[key])
            if problem := stalled(record, now):
                out[who]["problem"] = problem
            elif reason := record.get("refresh_due"):
                out[who]["waiting"] = reason
    return out


def log_stalled(db, now):
    """Return and remember each newly stalled recovery, without consuming any wake."""
    reports = []
    for who, record in (read(db, STATE) or {}).items():
        if record.get("refresh"):
            continue  # The driver records one actionable reason for a stalled refresh.
        problem = stalled(record, now)
        if problem and record.get("logged_problem") != problem:
            put(db, STATE, who, dict(record, logged_problem=problem))
            reports.append((who, problem))
    return reports
