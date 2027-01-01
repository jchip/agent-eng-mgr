"""Restart one old, cleared member with its exact session, or with a new one if the cleared one was never saved. The loop calls step() once a round, and it does one phase.

There is no record of its own. The claim names the old process and a choice to start anew, launch.json has the restart that is under way,
and the running process shows the rest:
    old process, no open restart    claimed: stop it and start it again
    open restart                    go on from its saved stage. No signal is sent twice, no line is typed twice
    another process                 started: check the session, then give the member back"""
from contextlib import contextmanager
import os
import subprocess
import time
import uuid

from agents import resume, shell
from agents.claude_probe import process_started_at
from agents.member_lifecycle import local, require
from agents.terminal_launch import lifecycle
from domain.errors import No
from domain.team import called
from domain.values import SESSION_ID
from store.state import SERVER_PIN, read, value
from . import assistant_refresh as claims, embedded_runtime, idle_rotation, integration_restart, lead_cache
from .lead_relaunch import FENCE, SIGNALLED, STOPPED, STOPPING, TYPED, _mark
from .progress import completed

SETTLE = 90         # seconds for the end of the old process, and for the new one to show its session
_UNVERIFIED = (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError, AttributeError)


class Unavailable(No):
    """This session can't be resumed exactly. There is no other way to restart it here."""


def step(io, source, tell, log):
    """io: the member restart checks. tell(db, who, text) gives the lead a notice. Returns the member it worked on."""
    cfg = source.team()
    with claims._copy(cfg) as db:
        if read(db, "mode") != "live":
            return None
        held, launch, now = claims.holder(db), io.launch.records(), time.time()
        done = {who for who, item in launch.get("relaunch", {}).items()
                if "stage" in item and who in cfg["members"] and not held
                and claims.failure(db, who, [item["record"]["pid"], item["record"]["birth"]])}
        outdated = not held and claims.outdated(db, io, cfg, launch)
    if outdated:
        with source.data() as db:
            outdated = claims.drop_outdated(db, io, source, cfg, launch, outdated)
        for who in outdated:
            log(f"REFRESH {who}: dropped an outdated failure. It only waits")
    for who in done:
        _mark(io, who, None)            # its failure was saved, then the loop ended
    if held:
        return _advance(io, source, cfg, held, tell, log) if held["role"] == "member" else None
    for who in cfg["members"]:
        record = launch.get("panes", {}).get(who, {})
        if local(cfg, who) and "birth" in record and claims.age([record["pid"], record["birth"]], now) >= claims.MAX_AGE:
            try:
                claims.claim_member(io, source, who)
            except No:
                continue                # status shows why
            log(f"REFRESH {who} claimed")
            return who


def _advance(io, source, cfg, held, tell, log):
    who, process, now = held["who"], held["process"], time.time()
    launch = io.launch.records()
    item, record = launch.get("relaunch", {}).get(who), launch.get("panes", {}).get(who, {})
    try:
        if item:
            late = now - item["at"] >= SETTLE
            if _lives(io, item["record"]):
                reason = "it did not end after the stop signal"
            else:
                reason = _attempt(lambda: _start(io, source, who, process))
        elif [record.get("pid"), record.get("birth")] == process:
            reason, late = _attempt(lambda: _restart(io, source, who, process)), False
            if reason and who not in io.launch.records().get("relaunch", {}):
                with source.data() as db:       # no signal was sent, so the member just goes on
                    claims.release(db, who, process)
                log(f"REFRESH {who} put off: {reason}")
                return who
        else:
            reason = _attempt(lambda: _give_back(io, source, cfg, who, process, record, log))
            late = "birth" not in record or claims.age([record["pid"], record["birth"]], now) >= SETTLE
    except Unavailable as e:
        reason, late = str(e), True
    if reason and late:
        with source.data() as db:
            if claims.fail(db, who, process, reason, now):
                tell(db, who, f"The refresh of {called(cfg, who)} failed: {reason}. It is not tried again. "
                              "If its window shows only a shell, aem start brings it back")
        if who in io.launch.records().get("relaunch", {}):
            _mark(io, who, None)
        log(f"REFRESH {who} failed: {reason}")
    return who


def _attempt(do):
    """None, or why it didn't work now."""
    try:
        do()
    except Unavailable:
        raise
    except No as e:
        return str(e)
    except _UNVERIFIED as e:
        return f"cannot verify it: {e}"


def _lives(io, record):
    return io.launch.process_started(record["pid"]) == record["birth"]


@contextmanager
def _fence(io, source, who, process):
    """Keep out aem start, team changes and lead deliveries. A dead loop's fence is dropped, but the claim stays."""
    mine = dict(who=who, kind=FENCE, pid=os.getpid())
    with io.alone():
        with source.data() as db:
            lead_cache.require_unfenced(db)
            _claimed(db, who, process)
            value(db, "lead_send_active", mine)
        try:
            yield
        finally:
            with source.data() as db:
                if read(db, "lead_send_active") == mine:
                    value(db, "lead_send_active", {})


def _claimed(db, who, process, *, fenced=False):
    held, active = claims.holder(db) or {}, read(db, "lead_send_active") or {}
    if (read(db, "mode") != "live" or [held.get(k) for k in ("who", "role", "process")] != [who, "member", process]
            or fenced and [active.get(k) for k in ("who", "kind", "pid")] != [who, FENCE, os.getpid()]):
        raise No("the refresh was taken away")


def _ready(io, source, db, who, process, proven):
    """Everything a stop needs, read anew: settings, launch records, row, recorded clear and the member itself."""
    _claimed(db, who, process, fenced=True)
    cfg, now = source.team(), time.time()
    found = claims.probe(io, source, db, cfg, who, now, proven) if local(cfg, who) else None
    if not found or found["process"] != process:
        raise No("the member's process changed")
    if reason := claims.judge(db, cfg, who, found, now):
        raise No(reason)
    if any(r.get("member") == who for r in (read(db, "reservations") or {}).values()):
        raise No("it is reserved for a timed task")
    launch = dict(found["launch"], relaunch={k: v for k, v in found["launch"].get("relaunch", {}).items() if k != who})
    row = io.launch._slot(cfg, launch, who, cfg["members"][who]["pane"])
    if not row or launch["relaunch"] or not launch["panes"][who].get("shell") or not launch["panes"][who].get("prompt"):
        raise No("no original shell, or another restart is open")
    lifecycle(cfg, io.window).check_shell(row)
    seen = found["seen"]
    anew = {k: seen.get(k) for k in ("model", "effort")} if found["deferred"] else None     # judge() allowed it
    return cfg, launch, row, idle_rotation.entry(db, who), seen["session"], (seen.get("_model_identity") or process)[:2], anew


def _plan(io, who, cfg, launch, row, clear, session, identity, anew):
    try:
        plan = resume.plan(cfg, who, io.launch.folder(), clear.get("before"), session, tuple(identity))
    except No as e:
        raise Unavailable(str(e)) from e
    if plan.reason and plan.reason == resume.deferral(cfg, who):
        if not anew:
            raise No(plan.reason)       # only put off
        return resume.anew(cfg, who, io.launch.folder(), session)
    if plan.args is None:
        raise Unavailable(plan.reason)
    return plan


def _restart(io, source, who, process):
    with _fence(io, source, who, process):
        _stop(io, source, who, process)
        completed()
        _type(io, source, who, process)


def _start(io, source, who, process):
    with _fence(io, source, who, process):
        _type(io, source, who, process)


def _proven(cfg, who, session, before):
    """The pair that the disk proves, for resume.absent() under the write lock. This walks folders, so call it outside."""
    return (session, before) if resume.absent(cfg, who, session, before) else ()


def _stop(io, source, who, process):
    """One TERM to the exact process, right after everything was checked twice."""
    def look():
        cfg = source.team()
        with claims._copy(cfg) as db:
            item = idle_rotation.entry(db, who)
        return _proven(cfg, who, item.get("session"), item.get("before"))

    proven = look()
    with source.data() as db:
        first = cfg, launch, row, *_ = _ready(io, source, db, who, process, proven)
        plan = _plan(io, who, *first)
        # Saved before anything is stopped. It must outlast the launch record of the restart.
        value(db, claims.CLAIM, dict(claims.holder(db), fresh=dict(item=first[3], shows=first[6]) if plan.fresh else None))
    record = launch["panes"][who]
    item = dict(record=record, session=plan.session, token=uuid.uuid4().hex, stage=STOPPING, at=time.time())
    io.launch._program(cfg, who, plan.args, item["token"], resume=None if plan.fresh else plan.session)
    try:
        state, proven = _mark(io, who, item), look()
        with source.data() as db:
            now = _ready(io, source, db, who, process, proven)
            if now != first or _plan(io, who, *now) != plan:
                raise No("the member changed before the stop")
            # What is outside of the locked database may have changed during that look.
            if source.team() != cfg:
                raise No("the settings, launch records or process changed before the stop")
            embedded_runtime.lifecycle().stop_for_resume(io.launch, cfg, who, row[4], state)
    except (No, *_UNVERIFIED):
        _mark(io, who, None)            # no signal was sent
        raise
    _mark(io, who, dict(item, stage=SIGNALLED))
    for _ in range(40):                 # no database lock is held here
        if not _lives(io, record):
            _mark(io, who, dict(item, stage=STOPPED))
            return
        time.sleep(.05)
    raise No("it did not end yet")


def _type(io, source, who, process):
    """Type the resume line once into the original shell. After that accept only the process that it started."""
    cfg, launch = source.team(), io.launch.records()
    item = launch["relaunch"][who]
    record, pane = item["record"], cfg["members"].get(who, {}).get("pane")
    require(cfg, who, "restart", pane)
    if launch["panes"].get(who) != record or pane != record["pane"] or _lives(io, record):
        raise No("no stopped member to start")
    row = io.launch._slot(cfg, launch, who, pane)
    if not row:
        raise No("cannot verify the original window")
    with claims._copy(cfg) as db:
        fresh = (claims.holder(db) or {}).get("fresh")
    proven = _proven(cfg, who, item["session"], fresh["item"]["before"]) if fresh and item["stage"] != TYPED else ()
    with source.data() as db:
        _claimed(db, who, process, fenced=True)
        session = None if _anew(db, io, cfg, who, item, proven) else item["session"]
    args = shell.command(cfg, who, io.launch.folder(), resume=session)
    _, line = io.launch._program(cfg, who, args, item["token"], resume=session)
    if item["stage"] == TYPED:
        new = io.launch.job(row, record["shell"])
        if not new or not shell.launched(new["pid"], line):
            raise No("the start line may have been submitted. It is not typed again")
        io.launch._record(cfg, launch, who, row, dict(new, prompt=record["prompt"]))
        return
    embedded_runtime.lifecycle().resume(io.launch, cfg, who, launch, row, line, record["shell"], preview=True)
    with source.data() as db:           # the wait for the prompt can be long
        _claimed(db, who, process, fenced=True)
        if source.team() != cfg or io.launch.records() != launch:
            raise No("the settings or launch records changed before the start")
        launch = _mark(io, who, dict(item, stage=TYPED))
    embedded_runtime.lifecycle().resume(io.launch, cfg, who, launch, row, line, record["shell"])


def _anew(db, io, cfg, who, item, proven):
    """Whether the saved choice is a new session. Until the line is typed, a thread that was saved meanwhile is resumed."""
    held = claims.holder(db)
    fresh = held.get("fresh")
    if fresh and item["stage"] != TYPED and not resume.absent(cfg, who, item["session"], fresh["item"]["before"], proven):
        if resume.deferred(cfg, who, io.launch.folder(), item["session"], tuple(held["process"])):
            raise No("it is not certain whether its cleared thread was saved")
        value(db, claims.CLAIM, dict(held, fresh=None))
        return False
    return bool(fresh)


def _give_back(io, source, cfg, who, process, record, log):
    """The new process must be ours and idle, with the cleared session or a new one as chosen. Then the member is free again."""
    launch = io.launch.records()
    pane = cfg["members"].get(who, {}).get("pane")
    if not record or not pane or not io.launch.verified(cfg, launch, who, pane, io.launch.panes(cfg)):
        raise No("its new process could not be verified")
    with claims._copy(cfg) as db:
        proven, fresh = (), (claims.holder(db) or {}).get("fresh")
        if fresh:
            proven = _proven(cfg, who, integration_restart._observe(io, source, db, cfg, who, record).get("session"), fresh["item"]["before"])
    with source.data() as db:
        _claimed(db, who, process)
        session = idle_rotation.entry(db, who).get("session")
        seen = integration_restart._observe(io, source, db, cfg, who, record)
        if fresh := claims.holder(db).get("fresh"):
            _adopt(db, cfg, who, fresh, seen, record, proven)
        elif not session or seen.get("session") != session or seen.get("user_prompt"):
            raise No("it does not show its cleared session")
        if io.window.server(cfg) != read(db, SERVER_PIN):
            raise No("the terminal server changed")
        io.forget(db, who)              # what the loop saw belongs to the old process
        claims.release(db, who, process)
    log(f"REFRESH {who} done: process {record['pid']}")


def _adopt(db, cfg, who, fresh, seen, record, proven):
    """A new, unused session takes the place of the cleared one. Its clear and handoff stay those for the next task."""
    item, session = fresh["item"], seen.get("session")
    if idle_rotation.entry(db, who).get("phase") not in (None, "cleared"):
        raise No("another clear of it has begun")
    idle_rotation.remember(db, who, item)       # a round may have seen the new session first
    if not idle_rotation.refresh_handoff(db, who, item):
        raise No("its handoff changed during the restart")
    if (not isinstance(session, str) or not SESSION_ID.fullmatch(session) or session in (item["session"], item["before"])
            or not resume.absent(cfg, who, session, item["before"], proven)
            or not claims.unused(db, cfg, who, seen, process_started_at(record["birth"]))):
        raise No("it does not show a new, unused session")
    for key, old in fresh["shows"].items():
        if old and seen.get(key) and str(seen[key]).lower() != str(old).lower():
            raise No(f"its {key} changed from {old} to {seen[key]}")
    new = {k: v for k, v in item.items() if k != "process"}
    idle_rotation.remember(db, who, dict(new, session=session))
