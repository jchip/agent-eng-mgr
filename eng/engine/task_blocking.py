"""Task prerequisites, machine availability and claims under the caller's lock."""
import time

from domain.errors import No
from domain.machine import Machine
from domain.task import dependency_reason
from store import queue, tasks as task_store
from store.db import get
from store.machines import MachineRepo


def in_use(db):
    return MachineRepo(db).holders()


def held(db, no):
    return MachineRepo(db).held(no)


def no_machine(db, cfg, no, wants, machine_holds_state, busy_resources, hm):
    """Why this task can't have these machines now, or None."""
    repo = MachineRepo(db)
    use = repo.leases()
    held_m, _ = machine_holds_state(db, cfg)
    busy = busy_resources(db, cfg)
    for m in wants:
        h = held_m.get(m)
        hold_text = f"until {hm(h['until'])}: {h['why']}" if h else ""
        machine = Machine(m, use.get(m), hold_text, busy[m]["why"] if m in busy else "")
        why = machine.blocked(repo.team, no)
        if why:
            return why
    return Machine.group_limit(cfg, set(use) | set(wants))


def hold(db, cfg, no, wants, until, no_machine):
    why = no_machine(db, cfg, no, wants)
    if why:
        raise No(why)
    repo = MachineRepo(db)
    for m in wants:
        repo.claim(m, cfg["meta"]["project"], "task", no, until)


def blocked(db, cfg, t, no_machine, hm):
    """Why nobody can start this READY task now, or None."""
    looks_at = task_store.linked(db, t["id"], "look_at")
    waits = []
    for n in task_store.prerequisites(db, t["id"]):
        if get(db, n)["state"] != "DONE":
            waits.append(n)
        elif n not in looks_at:             # done is not enough: every look at it must be over too
            waits += task_store.open_look_ids(db, n)
    if waits:
        return dependency_reason(waits)
    if t["not_before"] and time.time() < t["not_before"]:
        return f"not before {hm(t['not_before'])}"
    why = no_machine(db, cfg, t["id"], task_store.linked(db, t["id"], "machines"))
    if why:
        return why
    most = cfg.get("limits", {}).get("running_at_most", {}).get(str(t["priority"]))
    running = queue.running_count(db, t["priority"])
    if most is not None and running >= most:
        return f"{most} tasks of priority {t['priority']} run already"
    return None
