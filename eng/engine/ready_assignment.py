"""Choose one member per READY task and keep the choice until handoff or invalidation."""
import time

from domain.assistants import member as assistant
from domain.machine import Machine
from domain.member import rank_order
from store import assignment, loop_notices, loop_tasks, queue
from store.machines import MachineRepo
from store.state import value


KEY = "ready_assignments"
MARKER = " choice "
JAM_SIDE = 0


def current(picker, db, cfg, *, tasks=None, states=None, now=None):
    saved = value(db, KEY) if value(db, "mode") == "live" else None
    if not saved:
        return {}
    tasks = {t["id"]: t for t in tasks} if tasks is not None else None
    states = (value(db, "states") or {}) if states is None else states
    now = time.time() if now is None else now
    choices = {}
    for who, item in saved.items():
        t = tasks.get(item["task"]) if tasks is not None else queue.ready_task(db, item["task"])
        if valid(picker, db, cfg, who, item, t, states, now):
            choices[who] = t
    return choices


def valid(picker, db, cfg, who, item, t, states, now, *, check_return=True):
    member = cfg["members"].get(who)
    if t is None or not member or (assistant(member).external and not member.get("send")):
        return False
    if queue.blocked_by_wait(db, who, item.get("wait") is not None or not member.get("send")):
        return False
    main = picker.running(db, who)
    if main and not t["side"]:
        return False
    if item.get("wait") is not None:
        waits = value(db, "untils") or {}
        if item["wait"] == JAM_SIDE:
            if not main or str(main["id"]) in waits:
                return False
        else:
            wait = waits.get(str(main["id"]), {}) if main else {}
            if wait.get("id") != item["wait"] or wait.get("ended") or now >= wait["by"]:
                return False
    reservations = value(db, "reservations") or {}
    my_res = next((int(tid) for tid, r in reservations.items() if r.get("member") == who), None)
    if picker.reason(db, cfg, who, t, picker.side_running(db, who), my_res, reservations, states, now,
                     check_return=check_return):
        return False
    return available(states.get(who, {})) or in_progress(db, who, item, now, picker.assignment_grace)


def available(s):
    return (s.get("state") in ("idle", "shell") and not s.get("draft") and not s.get("dialog")
            and (s.get("quota") is None or s["quota"] >= 1))


def in_progress(db, who, item, now, grace):
    prompt = loop_notices.last_task_delivery(db, who, "next", item["task"], 0, skip_next=False) or 0
    prep = loop_notices.latest_typed(db, who, "save", "clear", "restart")
    last = max(prep, prompt)
    return last >= item["at"] and 0 <= now - last < grace


def plan(picker, db, cfg, states, candidates, now):
    tasks = queue.ready(db)
    kept = current(picker, db, cfg, tasks=tasks, states=states, now=now)
    choices = {who: picker.options(db, cfg, who, side_only=wait is not None, assigned=kept, prefer=False, tasks=tasks)[0]
               for who, wait in candidates.items() if who not in kept}
    result = dict(kept)
    if any(choices.values()):
        result.update(match(cfg, choices, capacity(db, cfg, tasks, kept), assignment.order(db)))
    if value(db, "mode") == "live":
        before = value(db, KEY) or {}
        after = {who: before[who] if who in kept else dict(task=t["id"], at=now, wait=candidates[who])
                 for who, t in result.items()}
        if after != before:
            value(db, KEY, after)
    return result


def capacity(db, cfg, tasks, kept):
    limits = cfg.get("limits", {}).get("running_at_most", {})
    remaining = {int(p): limit - queue.running_count(db, int(p)) for p, limit in limits.items()}
    priority = {t["id"]: t["priority"] for t in tasks}
    machines = {no: set(loop_tasks.machines(db, no)) for no in priority}
    used = set(MachineRepo(db).leases())
    already = {t["id"] for t in kept.values()}

    def room(no, selected):
        pending = already | selected
        category, wants = priority[no], machines[no]
        if category in remaining and sum(priority[n] == category for n in pending) >= remaining[category]:
            return False
        if not wants:
            return True
        prepared = set().union(*(machines[n] for n in pending))
        return not (wants & prepared or Machine.group_limit(cfg, used | prepared | wants))

    return room


def match(cfg, choices, room, before=()):
    members = cfg["members"]
    tasks = {t["id"]: t for options in choices.values() for t in options}
    order = {who: [t["id"] for t in options] for who, options in choices.items()}
    eligible = {no: [] for no in tasks}
    for who, options in order.items():
        for no in options:
            eligible[no].append(who)
    for no, peers in eligible.items():
        level = tasks[no]["level"]
        peers.sort(key=lambda w: (rank_order(cfg, level, w), level not in members[w].get("takes_first", ()),
                                  not members[w].get("first"), w))

    selected, taken = {}, set()
    while True:
        offers = [(who, next((no for no in options if no not in taken and room(no, taken)), None))
                  for who, options in order.items() if who not in selected]
        offers = [(who, no) for who, no in offers if no is not None]
        if not offers:
            break
        offered = {no for _, no in offers}
        offers = [(who, no) for who, no in offers if not any((first, no) in before for first in offered)]
        best = {no: next(w for w in eligible[no] if w not in selected) for _, no in offers}
        _, no = next((offer for offer in offers if best[offer[1]] == offer[0]), offers[0])
        selected[best[no]] = no
        taken.add(no)

    def place(no, visited):
        # Move an existing choice only to give otherwise unassigned work to an eligible member.
        for who in eligible[no]:
            if who in visited:
                continue
            visited.add(who)
            if who not in selected or place(selected[who], visited):
                selected[who] = no
                return True
        return False

    for no in tasks:
        if no not in taken and len(selected) < len(order) and room(no, taken) and place(no, set()):
            taken.add(no)
    return {who: tasks[no] for who, no in selected.items()}


def key(db, who, task, base):
    item = (value(db, KEY) or {}).get(who)
    if item and item["task"] == task and value(db, "mode") == "live":
        return f"{base}{MARKER}{item['at']}"
    return base


def matches(db, cfg, notice, pick):
    who, no, key_string = notice["member"], notice["task"], notice["key"]
    if MARKER not in key_string:
        return True
    base = key_string.split(MARKER, 1)[0]
    if key(db, who, no, base) != key_string.partition(" reopened ")[0]:
        return False
    selected, _ = pick(db, cfg, who, assignment_only=True)
    return selected is not None and selected["id"] == no


def chosen(db, task):
    return any(item["task"] == task for item in (value(db, KEY) or {}).values())


def invalidate(db, task):
    """Drop any stale handout for the task without clearing timed reservations."""
    choices = value(db, KEY) or {}
    remaining = {w: item for w, item in choices.items() if item["task"] != task}
    if remaining != choices:
        value(db, KEY, remaining)


def release(db, task):
    """Drop the task's handout, timed reservation and preferred member. Its state file stays."""
    invalidate(db, task)
    reservations = dict(value(db, "reservations") or {})
    if reservations.pop(str(task), None) is not None:
        value(db, "reservations", reservations)
    deferred = dict(value(db, "deferred") or {})
    if (deferred.get(str(task)) or {}).get("prefer"):
        deferred[str(task)] = {**deferred[str(task)], "prefer": None}
        value(db, "deferred", deferred)
