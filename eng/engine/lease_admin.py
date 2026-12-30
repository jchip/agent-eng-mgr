"""Lease administration and release of running assignments."""

import shlex
import time

from domain.errors import No
from domain.task import report_text
from domain.team import called, lead_only
from store import reports, tasks as task_store
from store.db import get, note, put
from store.machines import MachineRepo
from store.reports import message


def take(team, data, clock, hold, hm, /, who, machine, no, until):
    cfg = team()
    if machine not in cfg.get("machines", {}):
        raise No(f"the machines are {', '.join(cfg.get('machines', {}))}")
    with data() as db:
        t = get(db, no)
        if t["member"] != who or t["state"] != "RUNNING":
            raise No(f"task {no} does not run with you")
        until = clock(until)
        hold(db, cfg, no, [machine], until)
        note(db, who, no, f"took {machine} until {hm(until)}")
    return f"{machine} is yours until {hm(until)}"


def free(team, data, machine_holds_state, /, who, machine, force=False):
    cfg = team()
    if force:
        lead_only(cfg, who, "use --force")
    with data() as db:
        repo = MachineRepo(db)
        lease = repo.leases().get(machine)
        if not lease:
            if machine in machine_holds_state(db, cfg)[0]:
                raise No(f"{machine} is held by the lead: eng hold-machine {machine} --off")
            raise No(f"{machine} is not in use")
        no = lease.holder(repo.team)
        if lease.kind == "job":
            raise No(f"{machine} belongs to {no}")
        mine = isinstance(no, int) and (get(db, no)["member"] == who or who in cfg["meta"]["lead"])
        if not mine and not force:
            raise No(f"{machine} belongs to task {no}")
        repo.free(machine)
        owner = isinstance(no, int) and get(db, no)["member"]
        if owner and owner != who:
            message(db, owner, f"{machine} was taken from you by {called(cfg, who)}, task {no}. Don't use it")
        note(db, who, no if isinstance(no, int) else None, f"freed {machine} of task {no}")
    return f"{machine} is free"


def free_hint(who, machines):
    return ", then ".join(f"eng free {shlex.quote(m)} --from {shlex.quote(who)}" for m in machines)


def free_task(team, data, held, free_hint, drop_until, record_rest, keep, notice, /, who, no, why):
    """Hands a running task back: READY again, never for the same member, and the lead gets a notice."""
    cfg = team()
    why = report_text(why, attachment=False)
    with data() as db:
        t = get(db, no)
        machines = held(db, no)
        if t["member"] != who or t["state"] != "RUNNING":
            hint = f". To free its machines: {free_hint(who, machines)}" if machines and (
                t["member"] == who or who in cfg["meta"]["lead"]) else ""
            raise No(f"task {no} does not run with you{hint}")
        if machines:
            raise No(f"it still holds {', '.join(machines)}: {free_hint(who, machines)}")
        put(db, no, state="READY", member=None, due=None, note=f"{called(cfg, who)} handed it back: {why}")
        drop_until(db, no)
        task_store.exclude(db, no, who)
        at = time.time()
        if not t["side"]:
            record_rest(db, who, at)
        lid = reports.log_action(db, at, who, no, f"handed back: {why}")
        keep(db, [notice("NOW", f"freed {lid}", who, no, f"handed back: {why}", "lead")], at)
    return f"task {no} is READY again, never for {called(cfg, who)}"
