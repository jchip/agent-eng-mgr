"""Decide which task reports, deadlines and resource conflicts need attention."""
import time

from domain.clock import ClockTime, QuietWindow, mins, wait_time
from domain.idle_cache import assess
from domain.machine import holder_label
from domain.notice import notice
from domain.team import called
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices, loop_tasks
from store.db import get
from store.machines import MachineRepo
from store.queue import running, side_running
from store.state import value
from . import idle_rotation, wait_compact


def in_quiet_time(cfg, now):
    spec = cfg.get("limits", {}).get("quiet")
    if not spec:
        return False
    local = time.localtime(now)
    return QuietWindow.parse(spec).contains(ClockTime(local.tm_hour, local.tm_min))


def judge(db, cfg, states, now, of_reports, of_time, machine_checks, team_checks,
          of_out_member, of_member, external, never_type, assign_ready, cache_advice):
    """All that is to be done now, as notices. The mark is ACT, NOW or LATER. A key counts only once."""
    out = of_reports(db, cfg, now)

    def tell(mark, key, member, task, text, types=None):
        out.append(notice(mark, key, member, task, text, "" if types else "lead", types))
    of_time(db, now, tell)
    for check in machine_checks:
        check(db, cfg, now, tell)
    for check in team_checks:
        check(db, cfg, states, now, tell)
    assignments = assign_ready(db, cfg, states, now)
    wakes = (value(db, "timed_wakes") or {}) if value(db, "mode") == "live" else {}
    for who, s in states.items():
        m, key = cfg["members"][who], wakes.get(who)
        if s["state"] == "waiting" and s.get("dialog") and not m.get("out"):
            wait_compact.observe(db, cfg, who, s, now)      # its wait counts, but nothing goes into a dialog
            tell("NOW", f"dialog {who} {s['since']}", who, None, f"Open dialog — {s['dialog']}")
            continue
        first = len(out)
        if m.get("out"):
            of_out_member(db, cfg, who, s, now, tell)
        elif m.get("manage_context"):
            pos = len(out)
            of_member(db, cfg, who, s, now, tell, assignments)
            if (key and idle_rotation.permits(db, cfg, who, s, now, Action.NEXT, key)
                    and not never_type(db, who, s["state"], what=Action.NEXT, answer=True)
                    and not loop_notices.was_typed(db, key)):
                out.insert(pos, notice("ACT", key, who, None, "a timed result is ready", "", Action.NEXT.value))
        elif (key and s["state"] == "idle" and (m.get("answer_send") or not (external(m) or m.get("send")))
              and not never_type(db, who, s["state"], what=Action.NEXT.value, answer=True)
              and not loop_notices.was_typed(db, key)):
            tell("ACT", key, who, None, "a timed result is ready", Action.NEXT.value)
        else:
            of_member(db, cfg, who, s, now, tell, assignments)
        risk = assess(cfg, who, s, now)
        if risk and risk["warn"] and (risk_key := _idle_cache_key(db, who, s)):
            handled = value(db, "mode") == "live" and any(
                n["types"] in idle_rotation.RESET_ACTIONS and not loop_notices.was_typed(db, n["key"]) for n in out[first:])
            more = " AEM takes care of it in this round." if handled else cache_advice(db, cfg, who, s, now, risk["risk"])
            out.insert(first, notice("NOW", risk_key, who, None, risk["message"] + more, "lead"))
    return out


def _idle_cache_key(db, who, s):
    """One warning per running task, or per idle episode without one. None during a log wait, until its member picks up the end."""
    task = running(db, who) or side_running(db, who)
    if not task:
        return f"idle-cache {who} {float(s['since'])} {s.get('session', '')}"
    if str(task["id"]) not in (value(db, "untils") or {}):
        return f"idle-cache task {task['id']}"


def _nogo_urgent(db, cfg, r, now, risk):
    """True when a NO GO must wake the lead at once (second NO GO, --escalate, deadline at risk, or configured keyword)."""
    others = loop_tasks.looks_at(db, r["task"])
    prev = loop_activity.previous_rejections(db, r, others)
    if prev >= 1:
        return True
    if r["id"] in set(value(db, "escalated_reports") or []):
        return True
    esc_tasks = set(value(db, "escalate_tasks") or [])
    rel = [r["task"], *others]
    if any(tid in esc_tasks for tid in rel):
        return True
    soon = loop_tasks.timed_dependent_due(db, rel, now + risk)
    if soon:
        return True
    for tid in rel:
        due = loop_tasks.due(db, tid)
        if due and due < now:
            return True
    pats = cfg.get("limits", {}).get("nogo_now") or []
    if pats:
        titles = [r["title"]] + [get(db, o)["title"] for o in others]
        hay = " ".join([r["line"], *titles]).lower()
        if any(p.lower() in hay for p in pats):
            return True
    return False


def of_reports(db, cfg, now, _nogo_urgent, same_report):
    now = time.time() if now is None else now
    out, seen = [], set(value(db, "seen") or ())
    told = seen | set(loop_notices.keys(db))
    for r in loop_activity.unnotified_reports(db):
        key = f"report {r['id']}"
        if key in seen:
            continue
        if r["chain_reason"]:
            text = r["chain_reason"]
            if r["state"] in ("DONE", "GO"):
                text += f". {r['state']}: {r['line']} ({r['file']})"
            out.append(notice("NOW", key, r["member"], r["task"], text, "lead"))
            continue
        twins = loop_activity.duplicate_reports(db, r, r["at"] - same_report)
        if any(f"report {i}" in told for i in twins):       # the same report again, and no new start between: told once
            continue
        told.add(key)
        is_wait = r["state"] == "WAIT" or (r["state"] == "QUESTION" and bool(wait_time(r["line"])))
        helper = "lead" if r["state"] in ("QUESTION", "WAIT") else cfg["kinds"].get(r["kind"], {}).get("helper", "lead")
        label = {"NOGO": "NO GO", "RED_KEEP": "RED (going on)"}.get(r["state"], r["state"])
        text = f"{label}: {r['line']}" + (f" ({r['file']})" if r["file"] else "")
        if is_wait:
            mark = "LATER"
        elif r["state"] == "NOGO":
            mark = "NOW" if _nogo_urgent(db, cfg, r, now) else "LATER"
        elif r["state"] in ("QUESTION", "RED_KEEP") or (r["state"] == "RED" and r["priority"] == 1):
            mark = "NOW"
        else:
            mark = "LATER"
        out.append(notice(mark, key, r["member"], r["task"], text, helper))
    return out


def of_p1_busy(db, cfg, now, tell, busy_resources, machine_holds_state, waits_for_task, threshold):
    """Escalates to NOW when a P1 READY task is stuck on a check-reported busy machine for threshold seconds."""
    busy = busy_resources(db, cfg, now)
    use = MachineRepo(db).holders()
    held_m, _ = machine_holds_state(db, cfg, now)
    since = dict(value(db, "p1_busy_since") or {})
    active = {}
    for t in loop_tasks.ready_at_priority(db, 1):
        if (t["not_before"] and now < t["not_before"]) or waits_for_task(db, t):
            continue
        for m in loop_tasks.machines(db, t["id"], ordered=True):
            if m in busy and use.get(m) != t["id"] and m not in held_m:
                k = f"{t['id']}:{m}"
                first_at = since.get(k, now)
                active[k] = first_at
                if now - first_at >= threshold:
                    tell("NOW", f"p1-busy {t['id']} {m} {int(first_at)}", None, t["id"],
                         f"P1 task {t['id']} stuck {mins(now - first_at)}: {m} is busy ({busy[m]['why']})")
    if active != since:
        value(db, "p1_busy_since", active)


def of_timed_machine(db, cfg, now, tell, busy_resources, machine_holds_state, waits_for_task, no_machine, hm, warn):
    """From 5 min before a timed READY task's start (and after), warns NOW if a machine blocks it, naming machine & holder."""
    repo = MachineRepo(db)
    leases = repo.leases()
    use = {m: lease.holder(repo.team) for m, lease in leases.items()}
    held_m, _ = machine_holds_state(db, cfg, now)
    busy = busy_resources(db, cfg, now)
    rows = loop_tasks.timed_ready(db, now + warn)
    for t in rows:
        if waits_for_task(db, t):
            continue
        machines = loop_tasks.machines(db, t["id"], ordered=True)
        if not machines:
            continue
        when = (f"starts at {hm(t['not_before'])} (in {mins(t['not_before'] - now)})"
                if now < t["not_before"]
                else f"due at {hm(t['not_before'])} (overdue {mins(now - t['not_before'])})")
        told_direct = False
        for m in machines:
            if use.get(m, t["id"]) != t["id"]:
                holder = use[m]
                if isinstance(holder, int):
                    ht = get(db, holder)
                    hwho = called(cfg, ht["member"]) if ht["member"] else "unassigned"
                    u = leases[m].until
                    u_s = f", until {hm(u)}" if u else ""
                    desc = f"held by task {holder} ({hwho}, {ht['state']}{u_s})"
                    hkey = f"task-{holder}"
                else:
                    desc = f"held by {holder_label(holder)}"
                    hkey = f"ext-{holder}"
            elif m in held_m:
                h = held_m[m]
                desc = f"held by {h.get('by', 'lead')} until {hm(h['until'])} ({h['why']})"
                hkey = f"hold-{int(h['until'])}"
            elif use.get(m) != t["id"] and m in busy:
                desc = f"busy ({busy[m]['why']})"
                hkey = "busy"
            else:
                continue
            told_direct = True
            tell("NOW", f"timed-machine {t['id']} {int(t['not_before'])} {m} {hkey}", None, t["id"],
                 f"timed task {t['id']} (P{t['priority']}) {when}, blocked by {m}: {desc}")
        if not told_direct:
            why = no_machine(db, cfg, t["id"], machines)
            if why:
                tell("NOW", f"timed-machine {t['id']} {int(t['not_before'])} group", None, t["id"],
                     f"timed task {t['id']} (P{t['priority']}) {when}, blocked: {why}")


def of_time(db, now, tell, hm):
    for t in loop_tasks.overdue_tasks(db, now):
        tell("LATER", f"over {t['id']} {t['due']}", t["member"], t["id"], f"its time ended at {hm(t['due'])}")
    for lease in MachineRepo(db).mine():
        if lease.kind != "task":
            continue
        t, until = get(db, lease.number), lease.until
        if not lease.is_overdue(now, t["state"] == "RUNNING"):
            continue
        text = f"{t['state']} and still holds {lease.machine}, "
        text += f"its time ended at {hm(until)}" if until else "with no end time"
        waits = loop_tasks.ready_for_machine(db, lease.machine)
        if waits:
            text += f". Task {', '.join(map(str, waits))} waits for it"
        mark = "NOW" if waits else "LATER"
        tell(mark, f"machine {lease.machine} {t['id']} {t['state']} {until} {mark}", t["member"], t["id"], text)


def of_bottleneck(db, cfg, states, now, tell, member_free, no_machine, blocked, misfit, threshold):
    """A READY task of priority 1 or 2 that only busy members may take, for threshold seconds or more, with what would free it."""
    reservations = value(db, "reservations") or {}

    def free(who, task):
        return member_free(db, cfg, who, task, states, reservations)

    since, seen = dict(value(db, "bottle") or {}), {}
    for t in loop_tasks.ready_through_priority(db, 2):
        machines = loop_tasks.machines(db, t["id"])
        taken = no_machine(db, cfg, t["id"], machines)
        if blocked(db, cfg, t) not in (None, taken):         # it waits for work, a time or a limit: not for members
            continue
        fits = [w for w in cfg["members"] if misfit(db, cfg, t, w) is None]
        if not fits or any(free(w, t) for w in fits):
            continue
        seen[str(t["id"])] = since.get(str(t["id"]), now)
        if now - seen[str(t["id"])] < threshold:
            continue
        help = f"a machine ({taken})" if taken else f"another member of level {t['level']}"
        if not taken:
            others = [w for w in cfg["members"] if w not in fits and misfit(db, cfg, t, w, ignore_only=True) is None]
            if others:
                others.sort(key=lambda w: (not free(w, t), w))
                help = f"another member: {', '.join(called(cfg, w) for w in others)}"
        tell("LATER", f"bottleneck {t['id']} {int(seen[str(t['id'])])}", None, t["id"],
             f"bottleneck: task {t['id']} (P{t['priority']}) waits {mins(now - seen[str(t['id'])])}, "
             f"only busy members may take it ({', '.join(called(cfg, w) for w in fits)}). "
             f"What would free it: {help}")
    value(db, "bottle", seen)
