"""Validate edits and update tasks, assignment lists and holds in one transaction."""

import time
from dataclasses import dataclass
from typing import Optional

from domain.clock import quiet_window
from domain.errors import No
from domain.member import SENIORITY
from domain.task import Task
from domain.team import called, lead_only, names_in
from store import assignment, reviews, tasks as task_store
from store.db import get, insert, note, put
from store.loop_activity import record_reopen
from store.machines import MachineRepo
from store.reports import message
from store.state import value
from store.tasks import LINKS, names, set_lists
from .lead_items import follows, open_items
from .lease_admin import free_hint
from .member_choice import not_for
from . import ready_assignment, review, review_chain
from .task_blocking import held


@dataclass
class Edit:
    opts: dict
    links: dict
    people: dict
    minimum: Optional[str]
    quiet: Optional[str]
    escalate: Optional[bool]
    before: Optional[int]
    chain: Optional[dict] = None


class TaskEditor:
    def __init__(self, *, team, data, clock, whose, hold, describe):
        self.team = team
        self.data = data
        self.clock = clock
        self.whose = whose
        self.hold = hold
        self.describe = describe

    def change(self, who, no, opts):
        """Add a task or edit the options supplied for an existing task."""
        cfg, edit = self.prepare(who, no, opts)
        with self.data() as db:
            return self.write(db, cfg, who, no, edit)[1]

    def prepare(self, who, no, opts):
        """Check what needs no transaction. Several edits can then be written in one."""
        cfg = self.team()
        lead_only(cfg, who, "add and edit tasks")
        return cfg, parse_options(cfg, no, dict(opts), clock=self.clock, whose=self.whose)

    def write(self, db, cfg, who, no, edit):
        """Write one prepared edit in the caller's transaction. Returns the task number and the answer."""
        no, before, act = write_task(db, cfg, who, no, edit)
        write_options(db, no, edit)
        if before and before["priority"] != get(db, no)["priority"]:
            assignment.forget_order(db, no)
        if edit.before is not None:
            move_before(db, no, edit.before)
        if before and before["state"] == "RUNNING" and "machines" in edit.links:
            repo = MachineRepo(db)
            current, wanted = set(repo.held(no)), set(edit.links["machines"])
            for machine in current - wanted:
                repo.free(machine)
            self.hold(db, cfg, no, wanted - current, before["due"])
        check_assignees(db, cfg, who, no, edit)
        if before and before["member"] and before["state"] not in ("DONE", "DROPPED"):
            if edit.opts.get("state") == "DROPPED":
                message(db, before["member"], f"STOPPED: task {no} was dropped. Don't go on with it")
            elif not get(db, no)["member"]:
                message(db, before["member"], f"STOPPED: task {no} is for somebody else now. Don't go on with it")
        closing = before and open_items(db, [before])
        note(db, who, no, act)
        return no, f"{act.split(':')[0]}\n" + self.describe(db, get(db, no)) + (follows(db, no) if closing else "")


def parse_options(cfg, no, opts, *, clock, whose):
    chain = review_chain.options(no, opts)
    minimum, before = opts.pop("seniority", None), opts.pop("before", None)
    if minimum is not None and minimum != "" and minimum not in SENIORITY:
        raise No(f"unknown seniority: {minimum}. Known: {', '.join(SENIORITY)}")
    links = {k: opts.pop(k) for k in LINKS if k in opts}
    ids = {m["name"]: i for i, m in cfg["members"].items()}
    people = {k: [ids.get(w) or whose(w) for w in opts.pop(k)] for k in ("only", "never", "look_by") if k in opts}
    if no is None:
        opts.setdefault("priority", 2)
        opts.setdefault("level", cfg["kinds"].get(opts["kind"], {}).get("level"))
    known(("kind", [opts.get("kind")], cfg["kinds"]), ("level", [opts.get("level"), opts.get("look_level")], cfg["levels"]),
          ("machine", links.get("machines", []), cfg.get("machines", {})),
          ("member", [w for given in people.values() for w in given], names_in(cfg)))
    if not opts.get("title", "-").strip():
        raise No("the title is empty")
    if opts.get("minutes", 1) < 1:
        raise No("--minutes must be 1 or more")
    if opts.get("not_before"):
        opts["not_before"] = clock(opts["not_before"])
    quiet = quiet_window(opts.pop("quiet")) if "quiet" in opts else None
    escalate = opts.pop("escalate") if "escalate" in opts else None
    if people.get("look_by"):
        opts["needs_look"] = True
    if opts.get("hold"):
        opts["state"] = "WAITS"
    return Edit(opts, links, people, minimum, quiet, escalate, before, chain)


def write_task(db, cfg, who, no, edit):
    opts, links, people = edit.opts, edit.links, edit.people
    if opts.get("continues") is not None:
        get(db, opts["continues"])
        if no is not None and opts["continues"] == no:
            raise No(f"task {no} cannot continue itself")
    if no is None:
        t, act = None, "added"
        no = insert(db, **opts)
    else:
        extra = [*opts, *links, *people, *(["quiet"] if edit.quiet is not None else []), *(["escalate"] if edit.escalate is not None else [])]
        if edit.minimum is not None:
            extra.append("seniority")
        if edit.before is not None:
            extra.append(f"before {edit.before}")
        t, act = get(db, no), "edited: " + ", ".join(extra)
        review.edited(db, t, opts, links)
        if "state" in opts:
            new_state(db, cfg, who, t, opts)
        if people.get("look_by"):
            for n in task_store.look_ids(db, no):
                raise No(f"task {n} is its look: aem edit {n} --only")
        if (t["state"] == opts.get("state", t["state"]) == "READY" and "not_before" in opts
                and (opts["not_before"] or None) != (t["not_before"] or None)):
            record_reopen(db, who, no)
        if opts:
            put(db, no, **opts)
    return no, t, act


def write_options(db, no, edit):
    opts, links, people = edit.opts, edit.links, edit.people
    minimum, quiet, escalate = edit.minimum, edit.quiet, edit.escalate
    if minimum is not None:
        assignment.require(db, no, minimum)
    if quiet is not None:
        qmap = dict(value(db, "task_quiet") or {})
        if quiet:
            qmap[str(no)] = quiet
        else:
            qmap.pop(str(no), None)
        value(db, "task_quiet", qmap)
    if escalate is not None:
        emap = set(value(db, "escalate_tasks") or [])
        if escalate:
            emap.add(no)
        else:
            emap.discard(no)
        value(db, "escalate_tasks", sorted(emap))
    if opts.get("state") == "DROPPED":
        for key in ("deferred", "reservations", "task_quiet"):
            d = dict(value(db, key) or {})
            if d.pop(str(no), None) is not None:
                value(db, key, d)
        emap = set(value(db, "escalate_tasks") or [])
        if no in emap:
            emap.discard(no)
            value(db, "escalate_tasks", sorted(emap))
    set_lists(db, no, links, people)
    review_chain.configure(db, no, edit)
    reviews.check_links(db)


def move_before(db, no, other):
    t, target = get(db, no), get(db, other)
    if other == no:
        raise No(f"task {no} cannot come before itself")
    if t["state"] not in ("READY", "WAITS"):
        raise No(f"task {no} is {t['state']}: --before is for a task that has yet to start")
    if target["state"] != "READY":
        raise No(f"task {other} is {target['state']}: --before needs a READY task")
    if target["priority"] != t["priority"]:
        raise No(f"task {other} has priority {target['priority']} and task {no} has {t['priority']}: --before needs the same")
    assignment.move_before(db, no, other)
    # A choice made in the old order must not go out. If this task has a member already, nothing is stale.
    if t["state"] == "READY" and not ready_assignment.chosen(db, no):
        for n in assignment.later(db, no):
            ready_assignment.invalidate(db, n)


def check_assignees(db, cfg, who, no, edit):
    people, minimum = edit.people, edit.minimum
    only = names(db, no, "only")
    if len(only) == 1 and only[0] in cfg["members"] and names(db, no, "look_by") == only:
        raise No(f"nobody can look: {called(cfg, only[0])} does the work")
    now = get(db, no)
    if now["state"] == "RUNNING" and (people or minimum is not None) and not_for(names, db, cfg, now, now["member"]):
        raise No(f"it runs with {called(cfg, now['member'])}. First --hold WHY")
    if now["state"] == "READY" and now["member"]:           # it goes back to its member, if that may still have it
        if now["member"] not in cfg["members"] or not_for(names, db, cfg, now, now["member"]):
            machines = held(db, no)
            if machines:
                raise No(f"it still holds {', '.join(machines)}: {free_hint(who, machines)}")
            put(db, no, member=None)


def known(*checks):
    for what, given, words in checks:
        for x in given:
            if x is not None and x not in words:
                raise No(f"unknown {what}: {x}. Known: {', '.join(sorted(words))}")


def new_state(db, cfg, who, t, opts):
    """The rules for --state and --hold. Fills opts."""
    no, state = t["id"], opts["state"]
    waits, machines = [], []
    if state == "DROPPED":
        waits = task_store.open_dependents(db, no)
        machines = held(db, no)
    Task.from_record(t).check_edit(state, called(cfg, t["member"]), waits, machines)
    assignment.mark_return(db, no, None)
    if state == "READY" and t["state"] in ("RED", "NOGO", "DONE", "DROPPED"):
        record_reopen(db, who, no)
    stops = value(db, "hold_stops") or {}
    if t["state"] == "RUNNING" and opts.get("hold"):
        stops[str(no)] = dict(member=t["member"], key=f"hold-stop {no} {time.time_ns()}")
        value(db, "hold_stops", stops)
    if t["hold"] and not opts.get("hold"):
        request = stops.pop(str(no), None)
        if request:
            value(db, "hold_stops", stops)
            if state == "READY" and not t["member"]:
                opts["member"] = request["member"]
        # Like an answered task, this is a new handout even without a clear.
        back = "back to READY: " if state == "READY" else ""
        note(db, who, no, f"{back}the hold ended: {t['hold']}")
    opts["hold"] = opts.get("hold", "")
    opts["due"] = None
