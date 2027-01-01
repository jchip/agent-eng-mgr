"""Track which running task has evidence of work across loop rounds."""
import time

from domain.clock import mins
from store import loop_activity, loop_tasks
from store.state import value

KEY = "task_activity"


def waiting(db, who, state, now):
    """A member can also wait on a timer or with the lead's permission."""
    allowed = (value(db, "idle_ok") or {}).get(who, {})
    return (allowed.get("until", 0) > now or (state.get("timer_end") or 0) > now
            or (state.get("state") == "waiting" and not state.get("dialog") and not state.get("draft")))


def resume_first(db, side, candidate):
    if not side or side["priority"] > candidate["priority"]:
        return False
    wait = (value(db, "untils") or {}).get(str(side["id"]))
    if wait and not wait.get("ended"):
        return False
    who = side["member"]
    return not waiting(db, who, (value(db, "states") or {}).get(who, {}), time.time())


def start_id(db, no):
    row = loop_activity.latest_start_entry(db, no)
    return row["id"] if row else 0


def picked(db, who, no):
    saved = value(db, KEY) or {}
    for item in saved.values():
        if item["member"] == who:
            item["focus"] = False
            item.pop("shell", None)
    now = time.time()
    saved[str(no)] = dict(member=who, start=start_id(db, no), focus=True, since=now, picked=now)
    value(db, KEY, saved)


def pause(db, who):
    """An approved wait ends observation even if it starts and ends between rounds."""
    saved = value(db, KEY) or {}
    active = {k: item for k, item in saved.items() if item["member"] != who}
    if active != saved:
        value(db, KEY, active)


def warnings(db):
    waits = value(db, "untils") or {}
    return {int(k) for k, item in (value(db, KEY) or {}).items()
            if item.get("warned") and (k not in waits or waits[k].get("ended"))
            and item["start"] == start_id(db, int(k))}


def shell_text(since, now):
    return (f"has waited {mins(now - since)} for its own command without aem until. "
            "Inspect the process and log for progress or a shared blocker. Set a follow-up time.")


def _excused(cfg, who, task, now):
    return cfg["members"].get(who, {}).get("out") or task["hold"] or (task["not_before"] or 0) > now


def _shell(db, cfg, s, task, item, now, tell, stuck):
    """Age the current command only on the handout that owns it. Transcript writes are not progress."""
    who, no = item["member"], task["id"]
    if _excused(cfg, who, task, now) or s.get("presence") in ("offline", "lost"):
        return
    at = item.get("picked") or loop_activity.latest_start(db, no, include_answer=True) or task["changed"]
    # The offer and a newer prompt can both arrive between rounds.
    asked, queued = s.get("asked"), s.get("queued_next")
    if not queued or queued != [asked, value(db, "folder"), who] or item.get("session") != s.get("session"):
        item["session"] = s.get("session")
        item["prompt"] = max(s.get("session_started_at") or 0, asked or 0)
    else:
        item["prompt"] = max(item.get("prompt", 0), s.get("before_next", 0))
    began, last = s["since"], item.get("command")
    source = [s.get(k) for k in ("session", "connector", "epoch")]
    if last and s.get("since_estimated"):       # the estimate starts again after each failed reading, the command doesn't
        began = last["since"] if last.get("source") == source else now
    item["command"] = dict(source=source, since=began)
    since = max(at, began, item["prompt"])
    due = task["due"]
    limit = min(stuck, task["minutes"] * 60) if task["minutes"] else stuck
    if now - since < limit and not (due and since < due <= now):
        return
    key = f"shell-over {who} {no} {item['start']} {s.get('session', '')} {float(began)} {float(since)}"
    item["shell"] = dict(key=key, since=since)
    tell("NOW", key, who, no, shell_text(since, now))


def observe(db, cfg, states, now, tell, stuck):
    saved, current = value(db, KEY) or {}, {}
    waits = value(db, "untils") or {}
    # A pending wake has no pickup yet. Credit busy time to just one handed-out task.
    focus = {}
    tasks = {str(t["id"]): t for t in loop_tasks.running_tasks(db)}
    for key, t in tasks.items():
        no, who = t["id"], t["member"]
        wait = waits.get(key)
        if (wait and not wait.get("ended")) or waiting(db, who, states.get(who, {}), now):
            continue
        start = start_id(db, no)
        item = saved.get(key, {}).copy()
        if item.get("start") != start or item.get("member") != who:
            item = dict(start=start, member=who)
        current[key] = item
        if not wait and (who not in focus or item.get("focus") or
                         (not t["side"] and not current[focus[who]].get("focus"))):
            focus[who] = key
    for key, item in current.items():
        no, who = int(key), item["member"]
        s = states.get(who, {})
        state = s.get("state")
        shell = item.pop("shell", None)
        if shell and state not in ("busy", "shell", "idle", "waiting") and not _excused(cfg, who, tasks[key], now):
            item["shell"] = shell       # a failed or missing reading is no recovery
        if state in ("busy", "idle", "waiting"):
            item.pop("command", None)
        if state in ("busy", "shell") and focus.get(who) == key:
            item.pop("since", None)
            item.pop("warned", None)
            if state == "shell":
                _shell(db, cfg, s, tasks[key], item, now, tell, stuck)
            continue
        since = item.setdefault("since", now)
        report = loop_activity.latest_member_report(db, no, who, since)
        since = max(since, report["at"] if report else since, waits.get(key, {}).get("ended_at") or since)
        item["since"] = since
        if now - since < 600:
            item.pop("warned", None)
        elif not item.get("warned"):
            item["warned"] = True
            tell("NOW", f"unattended {no} {since}", who, no,
                 "nobody is working on this RUNNING task. No activity for 10 minutes. Resume or reassign it.")
    if current != saved:
        value(db, KEY, current)
