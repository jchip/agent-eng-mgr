"""Stop one owned lead after its verified clear and start it again in the same shell. The loop's driver calls this.

`stop` and `start` are separate, so that the driver can commit its phase between them. What was done is kept in
launch.json before it is done. No signal is sent twice and no line is typed twice."""
from dataclasses import dataclass
import os
import signal
import subprocess
import time
from types import ModuleType
from typing import Callable
import uuid

from agents import agy_owner, resume, shell
from agents.terminal_launch import lifecycle
from domain.errors import No
from domain.team import lead_pane
from store.state import SERVER_PIN, read
from . import lead_reset_state as resets

FENCE = "refresh"       # the kind of lead_send_active that the driver holds around both steps
# How far an attempt came, saved before the next step. STOPPING: the signal may have been sent, or not.
STOPPING, SIGNALLED, STOPPED, TYPED = "stopping", "signalled", "stopped", "typed"
_UNVERIFIED = (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError, AttributeError)


@dataclass(frozen=True)
class RelaunchIO:
    launch: ModuleType
    window: ModuleType
    data: Callable
    team: Callable
    observe: Callable       # (cfg, who, pane, seat, pin) -> the reset observation of this lead
    quiet: Callable = None


def stop(io, who):
    """End the verified process and see its original shell again. Returns the session that `start` resumes."""
    try:
        with io.data() as db:
            first = cfg, state, row, held, seen = _ready(io, db, who)
            plan = _plan(io, *first, who)
        record, token = state["panes"][who], held.get("refresh_token") or uuid.uuid4().hex
        io.launch._program(cfg, who, plan.args, token, resume=plan.session)
        item = dict(record=record, session=plan.session, token=token, stage=STOPPING)
        try:
            state = _mark(io, who, item)
            with io.data() as db:
                _same_lead(io, db, who, first, state, plan)
                os.kill(record["pid"], signal.SIGTERM)
        except (No, *_UNVERIFIED):
            _mark(io, who, None)        # no signal was sent
            raise
        # The long waits hold no database lock. The fence and the record keep others out.
        state = _mark(io, who, dict(item, stage=SIGNALLED))
        _ended(io, record)
        prompt, _ = io.launch._prompt(cfg, state, row, record["shell"], lifecycle(cfg, io.window))
        if prompt.strip() != record["prompt"].strip():
            raise No("the lead ended, but its shell prompt changed")
        _mark(io, who, dict(item, stage=STOPPED))
        return plan.session
    except _UNVERIFIED as e:
        raise No(f"cannot verify the stop of {who}: {e}") from e


def _plan(io, cfg, state, row, held, seen, who):
    plan = resume.plan(cfg, who, io.launch.folder(), held["identity"][-1], seen["session"], tuple(seen["_model_identity"][:2]))
    if plan.args is None:
        raise No(plan.reason)
    return plan


def _same_lead(io, db, who, first, state, plan):
    """The last look. The session and process must be the planned ones. Counts and times may differ."""
    cfg, _, row, held, seen = first
    now = _ready(io, db, who, mine=True)
    if now[:4] != (cfg, state, row, held) or resets.identity(now[4]) != resets.identity(seen) or _plan(io, *now, who) != plan:
        raise No("the lead changed before the stop")
    # What is outside of the locked database may have changed during that look.
    if io.team() != cfg or io.launch.records() != state or not resets.valid_file(held):
        raise No("the settings, launch records or handoff changed before the stop")
    if not io.launch.verified(cfg, state, who, row[4], io.launch.panes(cfg)):
        raise No("AEM did not start this lead, or can't verify it")


def start(io, who):
    """Type the resume line once. After a crash, accept only the process that this very line started."""
    try:
        with io.data() as db:
            _fenced(db, who)
        cfg, state = io.team(), io.launch.records()
        item = state.get("relaunch", {}).get(who, {})
        record, pane = item.get("record"), lead_pane(cfg, who)
        if "stage" not in item or state["panes"].get(who) != record or not pane or pane != record["pane"]:
            raise No(f"no stopped lead {who} to start")
        if io.launch.process_started(record["pid"]) == record["birth"]:
            raise No("the old lead still runs")
        with io.data() as db:
            _start_guard(io, db, who, item, cfg, state)
        row = io.launch._slot(cfg, state, who, pane)
        if not row:
            raise No("cannot verify the original window")
        args = shell.command(cfg, who, io.launch.folder(), resume=item["session"])
        _, line = io.launch._program(cfg, who, args, item["token"], resume=item["session"])
        if item["stage"] == TYPED:
            new = io.launch.job(row, record["shell"])
            if not new or not shell.launched(new["pid"], line):
                raise No("the start line may have been submitted. It is not typed again")
            io.launch._record(cfg, state, who, row, dict(new, prompt=record["prompt"]))
        else:
            io.launch._run(cfg, state, who, row, line, record["shell"], preview=True)
            with io.data() as db:       # the wait for the prompt can be long
                _start_guard(io, db, who, item, cfg, state)
                state = _mark(io, who, dict(item, stage=TYPED))
            io.launch._run(cfg, state, who, row, line, record["shell"])
        new = io.launch.records()["panes"][who]
        return dict(session=item["session"], process=[new["pid"], new["birth"]])
    except _UNVERIFIED as e:
        raise No(f"cannot verify the start of {who}: {e}") from e


def _start_guard(io, db, who, attempt, cfg, launch):
    _fenced(db, who)
    held = resets.item(db, who)
    if held.get("refresh") and (held.get("phase") != "clearing" or held.get("problem")
                               or held.get("refresh_token") != attempt["token"]
                               or not resets.valid_file(held) or resets.guard(db, who).get("active")):
        raise No("the lead refresh handoff or guard changed before launch")
    if (io.team() != cfg or io.launch.records() != launch or (io.quiet and not io.quiet(cfg))
            or (held.get("refresh") and (read(db, "mode") != "live" or read(db, SERVER_PIN) != io.window.server(cfg)))):
        raise No("the lead settings, launch records or terminal activity changed before launch")


def _fenced(db, who):
    active = read(db, "lead_send_active") or {}
    if [active.get(k) for k in ("who", "kind", "pid")] != [who, FENCE, os.getpid()]:
        raise No("the refresh of this lead does not hold the delivery fence")


def _ready(io, db, who, *, mine=False):
    """All evidence for a stop, read anew: settings, launch records, pane row, held handoff and the lead itself."""
    _fenced(db, who)
    cfg, pin = io.team(), read(db, SERVER_PIN)
    pane = lead_pane(cfg, who)
    if not pane or not pin or pin != io.window.server(cfg) or read(db, "mode") != "live":
        raise No("no live, pinned pane of this lead")
    held = resets.item(db, who)
    if held.get("phase") != "clearing" or held.get("problem") or not resets.valid_file(held):
        raise No("no registered handoff with a submitted clear")
    if resets.guard(db, who).get("active"):
        raise No("the lead reset guard is active")
    if io.quiet and not io.quiet(cfg):
        raise No("the owner used the terminal recently")
    state = io.launch.records()
    if state.get("relaunch") and not (mine and list(state["relaunch"]) == [who]):
        raise No("another restart is open")
    row = io.launch._slot(cfg, state, who, pane)
    record = state.get("panes", {}).get(who, {})
    if (not row or not record.get("shell") or not record.get("prompt")
            or not io.launch.verified(cfg, state, who, pane, io.launch.panes(cfg))):
        raise No("AEM did not start this lead, or can't verify it")
    if held.get("refresh") and held["refresh"] != [record["pid"], record["birth"]]:
        raise No("the owned lead process changed before the stop")
    lifecycle(cfg, io.window).check_shell(row)
    if left := shell.left_behind(record["shell"]["pid"], record["pid"]):
        raise No(f"process {left[0]} would outlive the lead and keep its terminal busy")
    seen = io.observe(cfg, who, pane, io.window.seats(cfg), pin)
    if not seen or not resets.new_session(held, seen) or not resets.blank(seen):
        raise No("no verified clear of this lead")
    if held.get("refresh_session", seen["session"]) != seen["session"]:
        raise No("the cleared lead session changed before the stop")
    if (seen["state"] != "idle" or seen.get("hook_state") == "busy" or seen.get("reset_idle") is False
            or any(seen.get(k) for k in ("draft", "dialog", "background"))
            or seen["agent"] == "claude" and io.window.input_line(cfg, pane) != ""):
        raise No("the lead is not idle with an empty input")
    if not _below(seen["_model_identity"][0], record["pid"]):
        raise No("the session is not in the process that AEM started")
    return cfg, state, row, held, seen


def _below(pid, root):
    """The launcher of an assistant can run it as a child."""
    for _ in range(5):
        if pid == root:
            return True
        pid = agy_owner.process(pid)[1]
    return False


def recovered(io, cfg, who, launch, held):
    """Recover a launch recorded just before the driver went away."""
    pane = lead_pane(cfg, who)
    new = launch.get("panes", {}).get(who, {})
    session = held["refresh_session"]
    args = shell.command(cfg, who, io.launch.folder(), resume=session)
    _, line = io.launch._program(cfg, who, args, held["refresh_token"], resume=session)
    if (not pane or not io.launch.verified(cfg, launch, who, pane, io.launch.panes(cfg))
            or not shell.launched(new["pid"], line)):
        raise No("cannot verify the lead relaunched with the saved session")
    return dict(session=session, process=[new["pid"], new["birth"]])


def _ended(io, record):
    for _ in range(40):
        if io.launch.process_started(record["pid"]) != record["birth"]:
            return
        time.sleep(.05)
    raise No("could not confirm that the lead ended. It gets no second signal")


def _mark(io, who, item):
    """Save this attempt, or drop it, in the launch records as they are now."""
    state = io.launch.records()
    state.setdefault("relaunch", {}).pop(who, None)
    if item:
        state["relaunch"][who] = item
    io.launch.save(state)
    return state
