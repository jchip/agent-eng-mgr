"""Track which running task has evidence of work across loop rounds."""
import os
import time

from domain.clock import mins
from store import loop_activity, loop_tasks
from store.state import read, value

KEY = "task_activity"
FREE = "free_shells"        # {member: its command}, while it has no running task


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


def _forget_free(db, who):
    saved = value(db, FREE) or {}
    if who in saved:
        value(db, FREE, {w: item for w, item in saved.items() if w != who})


def picked(db, who, no):
    _forget_free(db, who)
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
    _forget_free(db, who)
    saved = value(db, KEY) or {}
    active = {k: item for k, item in saved.items() if item["member"] != who}
    if active != saved:
        value(db, KEY, active)


def warnings(db):
    waits = value(db, "untils") or {}
    return {int(k) for k, item in (value(db, KEY) or {}).items()
            if item.get("warned") and (k not in waits or waits[k].get("ended"))
            and item["start"] == start_id(db, int(k))}


def shell_text(shell, now, task=True):
    """One text for the lead and the member. The age counts from the process, or from when it was first noticed."""
    pid, started = shell.get("pid"), shell.get("started")
    age = f"running {mins(now - started)}" if started else f"running about {mins(now - shell.get('began', shell['since']))}, estimated"
    return (f"has waited {mins(now - shell['since'])} for its own command (PID {pid or 'unknown'}, {age}) "
            f"{'without aem until' if task else 'with no task'}. "
            "Inspect the process and log for progress or a shared blocker. Set a follow-up time.")


def task_shell(db, t, activity, waits):
    """The open alert of this task's current handout."""
    item = activity.get(str(t["id"]), {})
    if (t["state"] == "RUNNING" and not t["hold"] and str(t["id"]) not in waits and item.get("shell")
            and item["member"] == t["member"] and item["start"] == start_id(db, t["id"])):
        return item["shell"]


def free_shells(db):
    """{member: open alert} of the members without a running task."""
    taken = {t["member"] for t in loop_tasks.running_tasks(db)}
    return {who: item["shell"] for who, item in (read(db, FREE) or {}).items() if item.get("shell") and who not in taken}


def shell_alert(db, who, now):
    """The member's open alert as the lead sees it. Its key stays the same while the alert is open."""
    activity, waits = read(db, KEY) or {}, read(db, "untils") or {}
    for t in loop_tasks.running_tasks(db):
        if t["member"] == who and (shell := task_shell(db, t, activity, waits)):
            return dict(key=shell["key"], text=shell_text(shell, now), task=t["id"])
    shell = free_shells(db).get(who)
    return dict(key=shell["key"], text=shell_text(shell, now, task=False), task=None) if shell else None


def _excused(cfg, who, task, now):
    return cfg["members"].get(who, {}).get("out") or task and (task["hold"] or (task["not_before"] or 0) > now)


def _process(s, now):
    pid, started = s.get("shell_pid"), s.get("shell_started_at")
    return dict(pid=pid if type(pid) is int and pid > 0 else None,
                started=started if type(started) in (int, float) and 0 < started <= now else None)


def _alive(shell):
    try:
        os.kill(shell["pid"], 0)
        return True
    except (KeyError, TypeError, OSError, OverflowError):
        return False


def _own_line(db, s, item, who):
    """AEM's own line is the newest prompt, and nobody else asked since the last look at the command."""
    queued = s.get("queued_next")
    return (bool(queued) and queued == [s.get("asked"), value(db, "folder"), who]
            and item.get("session") == s.get("session") and s.get("before_next", 0) <= item.get("prompt", 0))


def _kept(db, shell, s, item, who):
    """A failed or missing reading is no recovery. Nor is a turn beside the same process, or one that AEM's own wake started."""
    state = s.get("state")
    return shell and (state not in ("busy", "shell", "idle", "waiting") or state == "busy" and (
        _alive(shell) if shell.get("pid") else _own_line(db, s, item, who)))


def _same_command(old, process, own):
    """What is known speaks for the command of the open alert. Without any evidence its clock decides."""
    if old and old.get("pid"):
        return process == {k: old.get(k) for k in process} or process["pid"] is None and _alive(old)
    return old and own and (process["started"] or 0) <= old.get("began", old["since"])


def _after_turn(db, s, item, who):
    """A turn ends the command's clock. Only one that AEM's own wake started leaves it to the process found afterwards."""
    last = item.get("command") or {}
    if s.get("state") == "busy" and last.get("pid") and last.get("started") and _own_line(db, s, item, who):
        item["command"] = dict(last, turn=True)
    elif s.get("state") in ("busy", "idle", "waiting"):
        item.pop("command", None)


def _clock(db, s, item, who, at, now, process):
    """When the current command began, and since when it counts. Transcript writes are not progress."""
    # The offer and a newer prompt can both arrive between rounds.
    asked, queued = s.get("asked"), s.get("queued_next")
    if not queued or queued != [asked, value(db, "folder"), who] or item.get("session") != s.get("session"):
        item["session"] = s.get("session")
        item["prompt"] = max(s.get("session_started_at") or 0, asked or 0)
    else:
        item["prompt"] = max(item.get("prompt", 0), s.get("before_next", 0))
    began, last = s["since"], item.get("command")
    source = [s.get(k) for k in ("session", "connector", "epoch")]
    if last and last.get("source") == source and all(process.values()) and process == {k: last.get(k) for k in process}:
        began = last["since"]
    elif last and s.get("since_estimated") and not last.get("turn"):       # the estimate starts again after each failed reading, the command doesn't
        began = last["since"] if last.get("source") == source else now
    item["command"] = dict(process, source=source, since=began)
    return began, max(at, began, item["prompt"])


def _shell(db, cfg, s, task, item, old, now, tell, limit):
    """Alert once per command, only on the handout that owns it. A member without a task has item["at"] instead."""
    who, no = item["member"], task["id"] if task else None
    if _excused(cfg, who, task, now) or s.get("presence") in ("offline", "lost"):
        return
    at = item.get("at", 0) if not task else (
        item.get("picked") or loop_activity.latest_start(db, no, include_answer=True) or task["changed"])
    process, own = _process(s, now), _own_line(db, s, item, who)
    began, since = _clock(db, s, item, who, at, now, process)
    if _same_command(old, process, own):
        item["shell"] = {**old, **{k: v for k, v in process.items() if v}}
        return
    due = task and task["due"]
    if task and task["minutes"]:
        limit = min(limit, task["minutes"] * 60)
    if now - since < limit and not (due and since < due <= now):
        return
    key = f"shell-over {who} {no or 'free'} {item.get('start', 0)} {s.get('session', '')} {float(began)} {float(since)}"
    if old and old.get("key") == key:
        process = {k: v or old.get(k) for k, v in process.items()}
    item["shell"] = dict(process, key=key, since=since, began=began)
    tell("NOW", key, who, no, shell_text(item["shell"], now, bool(task)))


def _observe_free(db, cfg, states, now, tell, limit, taken, before):
    """A command of a member without a running task. One left over from a task counts from the end of that task."""
    saved, current = value(db, FREE) or {}, {}
    for who in cfg["members"]:
        s = states.get(who, {})
        state = s.get("state")
        if who in taken or waiting(db, who, s, now):
            continue
        if state != "shell" and who not in saved:
            continue
        item = dict(saved.get(who) or dict(member=who, at=now if who in before else 0))
        shell = item.pop("shell", None)
        kept = _kept(db, shell, s, item, who)
        _after_turn(db, s, item, who)
        if state in ("busy", "idle", "waiting") and not kept and "command" not in item:
            continue
        if kept and not _excused(cfg, who, None, now):
            item["shell"] = shell
        if state == "shell":
            _shell(db, cfg, s, None, item, shell, now, tell, limit)
        current[who] = item
    if current != saved:
        value(db, FREE, current)


def observe(db, cfg, states, now, tell, stuck):
    saved, current = value(db, KEY) or {}, {}
    waits = value(db, "untils") or {}
    limit = cfg.get("limits", {}).get("shell_wait_minutes", stuck / 60) * 60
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
        if _kept(db, shell, s, item, who) and not _excused(cfg, who, tasks[key], now):
            item["shell"] = shell
        _after_turn(db, s, item, who)
        if state in ("busy", "shell") and focus.get(who) == key:
            item.pop("since", None)
            item.pop("warned", None)
            if state == "shell":
                _shell(db, cfg, s, tasks[key], item, shell, now, tell, limit)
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
    _observe_free(db, cfg, states, now, tell, limit, {t["member"] for t in tasks.values()}, {i["member"] for i in saved.values()})
    if current != saved:
        value(db, KEY, current)
