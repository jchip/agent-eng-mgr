"""Rows for member timers, scheduled work and log or command monitors."""
import os
import shlex
import time

from .navigation import Row


def stamp(at):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at)) if at else "now"


def timer_deadline(agent, now):
    """Only accept unexpired timestamps that the dashboard can display."""
    end = agent.get("timer_end", agent.get("last_timer_end"))
    if type(end) in (int, float) and end > now:
        try:
            time.localtime(end)
            return end
        except (OverflowError, ValueError, OSError):
            pass


def timers_part(s, now, *, scope=None):
    """The Timers pane. With scope, only the rows of those owners, without checks, file reads or private text."""
    items = []
    def add(key, kind, owner, due, label, *details, safe=(), status=""):
        if scope is not None:
            if owner not in scope:
                return
            details = safe
        name = s["called"].get(owner, owner or "unassigned")
        short = time.strftime("%H:%M", time.localtime(due)) if due else "now"
        state = status or ("due" if not due or due <= now else "waiting")
        parts = [(f"{short} ", "yellow"), (f"{name} ", "bold"), (kind + " ", "cyan"),
                 (state + " ", "dim"), (label, "")]
        row = Row(parts, key, f"{kind} · {name}", label, f"Status   {state}", *details)
        items.append((due or 0, row))

    _screen_timers(s, now, add)
    for u in s.get("untils", {}).values():
        times = f"Requested   {stamp(u['at'])}", f"Deadline   {stamp(u['by'])}"
        private = () if scope is not None else (f"Log   {u['file']}", "Match   " + " or ".join(u["matches"]),
                                                f"Offset   {u['pos']} bytes", "On match or timeout   aem next", u.get("line"))
        add(("until", u["id"], u["task"]), "Monitor", u["member"], u["by"], f"Task #{u['task']}",
            *times, *private, safe=times, status=u.get("ended") or "watching")
    _deferred_tasks(s, add, scope)
    if scope is None:
        _checks(s, add)
    for item in s.get("timed", []):
        add(("timed", item["id"]), f"{item['kind']} #{item['id']}", item["owner"], item["due"],
            item["name"] if scope is None else "Scheduled", *item["details"],
            safe=(f"Next run   {stamp(item['due']) if item['due'] else '-'}",), status=item["status"])
    rows = [row for _, row in sorted(items, key=lambda pair: pair[0])]
    return "⏰", "Timers", "cyan", str(len(rows)) if rows else "none scheduled", rows


def _screen_timers(s, now, add):
    for owner, agent in s["states"].items():
        end = timer_deadline(agent, now)
        if end and owner in s["called"]:
            stale = "timer_end" not in agent
            details = (f"Ends   {stamp(end)}", "Last known deadline. No command was recorded." if stale else
                       "Observed on the member screen. No command was recorded.")
            add(("timer", owner), "Timer", owner, end, "Member timer", *details, safe=details,
                status="unconfirmed" if stale else "")


def _deferred_tasks(s, add, scope):
    for task in s["tasks"]:
        if task["state"] != "READY" or not task["not_before"]:
            continue
        tid, due = str(task["id"]), task["not_before"]
        saved = s.get("deferred", {}).get(tid, {})
        reserved = s.get("reservations", {}).get(tid, {})
        who = saved.get("prefer") or task["member"] or reserved.get("member")
        if scope is not None and who not in scope:
            continue
        when = f"Not before   {stamp(due)}"
        if scope is not None:
            add(("task", tid), "Schedule", who, due, f"#{tid}", safe=(when,))
            continue
        state_file = saved.get("file")
        handoff = ""
        if state_file:
            label = "Handoff" if os.path.isfile(state_file) else "Handoff missing"
            handoff = f"{label}   {state_file}"
        add(("task", tid), "Schedule", who, due, f"#{tid} {task['title']}",
            when, f"Reserved for   {reserved['member']}" if reserved else "",
            handoff, "Resume through aem next",
            f"Task instructions   {task['job']}" if task["job"] else "")


def _checks(s, add):
    for check in (c for c in s.get("checks", []) if c.get("enabled", True)):
        last = s["check_state"].get(check["name"], {}).get("last_run")
        every = check.get("every", 60)
        add(("check", check["name"]), "Monitor", "team", last + every if last else None, check["name"],
            f"Every   {every}s", f"Last run   {stamp(last) if last else 'never'}",
            f"Timeout   {check.get('timeout', 10)}s", "Command   " + shlex.join(check["run"]))


def adapter_timers_part(s, rows, now, *, embedded=False, current=True):
    """The Timers pane of one adapter's members in rows. Without s, the deadlines come from the rows themselves."""
    if s is None:
        seen = {who: {key: row[key] for key in ("timer_end", "last_timer_end") if row.get(key) is not None}
                for who, row in rows.items() if current}
        s = dict(called={who: row.get("name", who) for who, row in rows.items()}, states=seen, tasks=[])
    elif not (embedded and current):
        s = {**s, "states": {}}
    return timers_part(s, now, scope=set(rows))
