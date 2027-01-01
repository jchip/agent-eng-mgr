"""aem team set: another size and model for a managed team, and the way back.

Each member changes in one transaction: no open task, new session, team.json. So team.json always tells what is there,
and the same command goes on after a failure. A new model comes into the same pane. Only sessions that AEM started end."""
import fcntl, json, os, subprocess
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace

from agents.member_lifecycle import local
from agents.terminal_launch import lifecycle
from domain.assistants import member as assistant
from domain.errors import No
from domain.model_roles import assign_roles
from domain.team import called, lead_only
from domain.team_size import describe, require_managed, resized, restored, runs, strays
from engine import embedded_runtime, integration_restart, lead_cache
from store import shuffle as roster_store
from store.db import folder
from store.state import SERVER_PIN, read, value
from store.timed import TimedRepo

import loop, shuffle, team_launch, team_windows, window
RECORD = "team_set"         # {before, undo, target}. The target is there until the change is finished
FAILURES = (No, OSError, subprocess.SubprocessError)


@dataclass
class Change:
    source: shuffle.ShuffleSource
    who: str                # the lead that asks
    cfg: dict
    goal: dict
    before: dict            # for aem team back
    undo: bool
    unfinished: bool
    panes: dict = field(default_factory=dict)       # {member: its pane, also when its program ended}
    rows: dict = field(default_factory=dict)        # {pane: [pid, dead, session, window, number, window name]}
    ended: set = field(default_factory=set)         # panes that this change ended
    recorded: bool = False
    done: list = field(default_factory=list)

    @property
    def leave(self):
        return [i for i in self.cfg["members"] if i not in self.goal["members"]]

    @property
    def start(self):
        was = self.cfg["members"]
        return [i for i, m in self.goal["members"].items()
                if i not in was or runs(was[i]) != runs(m) or strays(was[i]) or not self.live(i)]

    def live(self, who):
        return self.panes.get(who) in self.rows and self.rows[self.panes[who]][1] == "0"

    @property
    def session(self):
        return self.rows[self.cfg["meta"]["loop_pane"]][2]


def restart_io():
    return integration_restart.RestartIO(team_launch, window, loop.look, loop.read_timer, _alone, _work, _forget)


def restart_integration(who) -> str:
    return integration_restart.restart(restart_io(), shuffle._configured, who)


def team_set(who, count, model, agent=None, do=False):
    source = _source(who)
    with _alone():
        cfg = source.team()
        require_managed(cfg)
        record = _record(source)
        open_ = bool(record.get("target"))
        goal = assign_roles(resized(cfg, count, model, agent))
        return _run(Change(source, who, cfg, goal, record["before"] if open_ else cfg, False, open_), do)


def back(who):
    """Undoes the last aem team set. After aem team apply it is the way back from that."""
    source = _source(who)
    record = _record(source)
    try:
        with open(os.path.join(folder(), shuffle.BEFORE), encoding="utf-8") as f:
            last = json.load(f)
    except FileNotFoundError:
        last = None
    if not record or record["before"] != last:
        return shuffle.back(who)
    with _alone():
        cfg, target = source.team(), record.get("target")
        require_managed(cfg)
        again = bool(target and record["undo"])
        goal = assign_roles(restored(cfg, target if again else last))
        return _run(Change(source, who, cfg, goal, last if again else target or cfg, True, bool(target)), True)


def _source(who):
    source = shuffle._configured()
    lead_only(source.team(), who, "change the team")
    return source


def _record(source):
    with source.data() as db:
        return read(db, RECORD) or {}


@contextmanager
def _alone():
    with open(os.path.join(folder(), "team-set.lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise No("another aem team set or back is running") from None
        yield


def _run(change, do):
    _refuse(change.source.faults(change.goal))
    _observe(change)
    if not (change.leave or change.start or change.unfinished) and change.goal["members"] == change.cfg["members"]:
        return "the team is the same"
    base = lifecycle(change.cfg, window).base(change.cfg["meta"]["loop_pane"])
    lines, wrong = describe(change, base), _problems(change)
    if not do:
        return "\n".join(["PLAN, nothing was changed. To do it: --apply", *lines, *(f"NOT POSSIBLE NOW: {w}" for w in wrong)])
    _refuse(wrong)
    try:
        for who in [*change.leave, *change.start]:
            _step(change, who)
        _finish(change)
    except FAILURES as e:
        done = "\n  ".join(["done before that:", *change.done]) if change.done else "nothing was changed before that"
        raise No(f"{e}\n  {done}\n  To go on: the same command again. The way back: aem team back") from None
    cfg = change.source.team()
    pin = window.server(cfg)
    window.title(change.source.placed(cfg), pin=pin)
    return "\n".join(["DONE. The way back: aem team back", *lines, *_lost(change)])


def _refuse(wrong):
    if wrong:
        raise No("nothing was changed\n  " + "\n  ".join(wrong))

def _rows(cfg):
    return embedded_runtime.lifecycle().inventory(window, cfg)


def _observe(change):
    """The live pane of each member. A session that AEM started but could not write down any more counts too."""
    cfg, source = change.cfg, change.source
    with source.data() as db:
        pin = read(db, SERVER_PIN)
    if pin and pin != window.server(cfg):
        raise No("terminal restarted, so the panes may be others now: aem start")
    change.rows = _rows(cfg)
    if cfg["meta"]["loop_pane"] not in change.rows:
        raise No("the loop's window isn't there: aem start")
    placed = source.placed(cfg)["members"]
    live = [p for p, row in change.rows.items() if row[1] == "0"]
    adapter = embedded_runtime.lifecycle()
    for who in {**cfg["members"], **change.goal["members"]}:
        pane = placed.get(who, {}).get("pane")
        if pane not in change.rows:
            roster = cfg if who in cfg["members"] else change.goal
            pane = next((p for p in live if adapter.detect(team_launch, roster, who, p)), None)
        change.panes[who] = pane


def _problems(change):
    """Why it can't be done now. Nothing has been ended yet."""
    cfg, wrong = change.cfg, []
    seat, adapter = window.seats(cfg), embedded_runtime.lifecycle()
    for who in [*change.leave, *change.start]:
        pane = change.panes[who]
        roster = cfg if who in cfg["members"] else change.goal
        m = {**roster["members"][who], "pane": pane}
        name = f"{m['name']} ({who})"
        if not local(roster, who):
            wrong.append(f"{name}: lifecycle changes are unavailable for a remote member")
            continue
        if not change.live(who):
            if not lifecycle(cfg, window).can_remove_dead and adapter.dead_pane(team_launch, roster, who, pane):
                wrong.append(f"{name}: cannot remove an unverified dead terminal")
            continue
        if not adapter.detect(team_launch, roster, who, pane):
            wrong.append(f"{name}: AEM did not start the session in {pane}")
            continue
        if [p for p, row in change.rows.items() if p != pane and row[3] == change.rows[pane][3]]:
            wrong.append(f"{name}: its window has another pane too")
        seen = loop.look(m, seat) or {}
        state = seen.get("state")
        if state != "idle":
            wrong.append(f"{name}: it is not idle, but {state or 'unknown'}")
        elif seen.get("draft") or not assistant(m).external and window.input_line(cfg, pane) != "":
            wrong.append(f"{name}: a text stands in its input line")
    for who in (i for i in change.start if local(change.goal, i)):
        try:
            team_launch.command(change.goal, who)
        except FAILURES as e:
            wrong.append(str(e))
    try:
        with change.source.data() as db:
            lead_cache.require_free(db)
            for who in [*change.leave, *change.start]:
                wrong += _work(db, cfg, who, who in change.leave)
            if not wrong:
                for who in change.leave:
                    shuffle.leaves(db, change.goal, who, called(cfg, who), None, wrong)
                wrong += change.source.missed(db, cfg, change.goal)
            raise shuffle.Planned
    except shuffle.Planned:
        pass
    try:
        here = _seated(change, cfg)
        here["members"] = {i: m for i, m in here["members"].items() if m.get("pane")}
        team_windows.reshuffle(here)
    except FAILURES as e:
        wrong.append(str(e))
    return wrong


def _work(db, cfg, who, leaves):
    """Open tasks, also those that wait or are held. A machine lease belongs to one of them or to a job."""
    name = f"{called(cfg, who)} ({who})"
    wrong = [f"{name}: task {t['id']} is {'held' if t['hold'] else t['state']}" for t in roster_store.open_tasks(db, who)]
    if leaves:
        wrong += [f"{name}: its {item['kind']} {item['id']} is {item['status']}: aem {item['kind']} cancel {item['id']}"
                  for item in TimedRepo(db).items(active=True) if item["owner"] == who]
    return wrong

def _seated(change, cfg, only=None):
    cfg = deepcopy(cfg)
    for who in only or cfg["members"]:
        cfg["members"][who].pop("pane", None)
        if change.panes.get(who):
            cfg["members"][who]["pane"] = change.panes[who]
    return cfg


def _step(change, who):
    """One member. If its new session does not start, team.json says so, and the next try starts it."""
    source, goal = change.source, change.goal["members"].get(who)
    failed, adapter = None, embedded_runtime.lifecycle()
    with source.data() as db:
        lead_cache.require_free(db)
        old = source.team()
        cfg, was, pane = deepcopy(old), old["members"].get(who), change.panes[who]
        name = f"{(was or goal)['name']} ({who})"
        if not local(old if was else change.goal, who):
            raise No(f"{name}: lifecycle changes are unavailable for a remote member")
        wrong = _work(db, old, who, goal is None) if was else []
        if goal is None:
            del cfg["members"][who]
            if not wrong:
                shuffle.leaves(db, cfg, who, was["name"], None, wrong)
                wrong += source.missed(db, old, cfg)
        if wrong:
            raise No("; ".join(wrong))
        seated = deepcopy(old)
        seated["members"][who] = {**(was or goal), "pane": pane}
        husk = None if change.live(who) else adapter.dead_pane(team_launch, seated, who, pane)
        if goal is None and change.live(who):
            if not adapter.remove(team_launch, seated, who, pane):
                raise No(f"{name}: the session in {pane} was not ended. It is busy, or not AEM's")
            change.ended.add(pane)
        if goal:
            cfg = _with(cfg, who, was, goal, pane)
            try:
                now = (adapter.restart(team_launch, seated, who, pane, cfg) if change.live(who)
                       else adapter.add(team_launch, cfg, who, change.session))
            except FAILURES as e:
                if not change.live(who) or adapter.detect(team_launch, seated, who, pane):
                    raise       # nothing has ended
                failed = No(f"{name}: its session ended, and the new one did not start: {e}")
                now = pane if pane in _rows(cfg) else None
            change.panes[who] = now
            cfg = _seated(change, cfg, [who])
        if husk and not failed and adapter.remove_dead(window, seated, who, husk):
            change.ended.add(pane)
        _forget(db, who)
        _save(change, db, old, cfg, f"{name} {'left' if goal is None else 'ended' if failed else 'started'}")
    if failed:
        raise failed



def _with(cfg, who, was, goal, pane):
    """The settings with this member as it will be. A name that another member still has gets free in a later step."""
    others = {m["name"] for i, m in cfg["members"].items() if i != who}
    new = {k: v for k, v in goal.items() if k not in ("pane", "out")}
    if new["name"] in others:
        new["name"] = was["name"] if was else who
    new.update({k: v for k, v in (was or goal).items() if k == "out"})
    if pane:
        new["pane"] = pane
    cfg["members"][who] = new
    return assign_roles(cfg)


def _forget(db, who):
    """What the loop saw belongs to the session before, also what a round is looking at right now."""
    for name in ("states", "claude_models", "clear_contexts"):
        seen = read(db, name) or {}
        if who in seen:
            value(db, name, {i: s for i, s in seen.items() if i != who})
    counts = read(db, "replaced") or {}
    value(db, "replaced", {**counts, who: counts.get(who, 0) + 1})


def _finish(change):
    """Names, order and window numbers, when all sessions are there."""
    source, goal = change.source, change.goal["members"]
    with source.data() as db:
        lead_cache.require_free(db)
        old = source.team()
        ended = [f"{called(old, i)} ({i})" for i in change.start if not team_launch.owned(old, i, change.panes[i])]
        if ended:
            raise No(f"{', '.join(ended)}: the new session ended at once. Does its assistant know the model?")
        cfg = deepcopy(old)
        cfg["members"] = {i: {**cfg["members"][i], **({"name": goal[i]["name"]} if i in goal else {})}
                          for i in {**goal, **cfg["members"]}}
        cfg = assign_roles(cfg)
        placed, _ = team_windows.reshuffle(_seated(change, cfg), apply=True)
        for who, m in placed["members"].items():
            if "window" in m:
                cfg["members"][who]["window"] = m["window"]
        _save(change, db, old, cfg, "all sessions are there")
        value(db, RECORD, {"before": change.before, "undo": change.undo})


def _save(change, db, old, cfg, line):
    """team.json as a team apply writes it. The way back is written once, with the first thing that changes."""
    quiet = replace(change.source, write=lambda new, *name: None if name else change.source.write(new))
    value(db, "pins", shuffle.pins(db, old, cfg))
    shuffle._save(quiet, db, old, cfg, change.who, [line])
    if not change.recorded:
        change.source.write(change.before, shuffle.BEFORE)
        value(db, RECORD, {"before": change.before, "undo": change.undo, "target": change.goal})
        change.recorded = True
    change.done.append(line)


def _lost(change):
    """Panes that went away although nothing here ended them."""
    now = _rows(change.cfg)
    return [f"WARNING: pane {p} ended meanwhile. AEM did not end it" for p in change.rows
            if p not in now and p not in change.ended]
