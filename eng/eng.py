#!/usr/bin/env python3
import json, os, re, shlex, signal, sys, time
from functools import partial

from domain.errors import No
from domain.clock import ClockTime
from domain.member import Member, rank_order
from store import assignment
from domain.machine import Machine, holder_label
from domain.notice import notice
from store.machines import MachineRepo
from domain.queue import TaskQueue
from domain.task import Task, report_text
from domain.config import ConfigValidator
from domain.values import LoopMode
from domain.team import names_in, called, lead_only

from cli import timed
from cli.help_text import __doc__
from cli.parser import numbers, parser as build_parser, whole, words
from views.status import render as render_status
from plugins import machine as machine_plugins
from views.timed import terminal_text
from store.db import DatabaseError, col, folder, get, insert, note, put, transaction
from store.migrations import VERSION
from store import queue, reports, tasks as task_store
from store.tasks import LINKS, OPEN, LOOK, names, set_lists
from store.queue import last_task, running, side_running
from store.reports import message

import dash, lead_wake, loop, shuffle, team_launch, team_resize, team_start
from engine import integration_restart, workspace
from engine.workspace_bindings import WorkspaceBindings
from engine.work_deferral import WorkDeferral, drop_until
from engine.work_handoff import WorkHandoff, is_look, stopped
from engine.work_reports import WorkReports, report_file, still, store
from engine import admin_read, assistant_refresh, integration, lease_admin, loop_session, member_refresh, supervisor, task_answer, task_batch, task_edit, team_status, undelivered
from engine.lease_admin import free_hint
from cli import dispatch, remote
from cli.dispatch_bindings import DispatchBindings
from engine.loop_bindings import LoopBindings
from engine import member_choice, task_blocking
from engine.member_choice import answered_own_task
from engine.selection import Picker
from engine.task_blocking import held, in_use

PATIENCE = 30
RETURN_TIMEOUT = 15 * 60
faults = ConfigValidator.validate

# --- the team's folder and its settings
_warned_free_ok = set()
MAX_IDLE_OK = 45 * 60
_workspace = WorkspaceBindings(
    folder=lambda: folder(), faults=lambda cfg: faults(cfg),
    warn_free_ok=lambda *a: warn_free_ok(*a), team=lambda: team(),
    data=lambda: data(), missed=lambda *a: missed(*a), whose=lambda *a: whose(*a),
    write=lambda *a: write(*a), in_use=lambda db: in_use(db),
    hm=lambda at: hm(at), clock=lambda text: clock(text),
    transaction=lambda *a: transaction(*a), note=lambda *a: note(*a),
    now=lambda: time.time(), localtime=lambda *a: time.localtime(*a),
    strftime=lambda *a: time.strftime(*a), warned_free_ok=_warned_free_ok,
    patience=lambda: PATIENCE, max_idle_ok=lambda: MAX_IDLE_OK,
    machine_holds_state=lambda *a: loop.machine_holds_state(*a),
    invalidate_models=lambda *a: loop.invalidate_models(*a),
    remember_server=lambda *a: loop.remember_server(*a), value=lambda *a: loop.value(*a),
    clear_idle_ok=lambda *a: loop.clear_idle_ok(*a), idle_ok_state=lambda *a: loop.idle_ok_state(*a),
    clear_machine_hold=lambda *a: loop.clear_machine_hold(*a),
    drop_busy_notices=lambda *a: loop.drop_busy_notices(*a),
)
warn_free_ok = partial(workspace.warn_free_ok, _workspace)
team = partial(workspace.team, _workspace)
missed = partial(workspace.missed, _workspace)
whose = partial(workspace.whose, _workspace)
init = partial(workspace.init, _workspace)
config = partial(workspace.config, _workspace)
write = partial(workspace.write, _workspace)
out = partial(workspace.out, _workspace)
idle_ok = partial(workspace.idle_ok, _workspace)
hold_machine = partial(workspace.hold_machine, _workspace)
data = partial(workspace.data, _workspace)
hm = partial(workspace.hm, _workspace)
clock = partial(workspace.clock, _workspace)

# --- machines
def no_machine(db, cfg, no, wants):
    return task_blocking.no_machine(db, cfg, no, wants, loop.machine_holds_state, loop.busy_resources, hm)
def hold(db, cfg, no, wants, until): return task_blocking.hold(db, cfg, no, wants, until, no_machine)
def blocked(db, cfg, t): return task_blocking.blocked(db, cfg, t, no_machine, hm)

def not_for(db, cfg, t, who, *, ignore_only=False):
    return member_choice.not_for(names, db, cfg, t, who, ignore_only=ignore_only)
def observed_busy(db, who, seconds=0): return member_choice.observed_busy(loop.value, loop.DEAD, db, who, seconds)
def open_return(db, cfg, t): return member_choice.open_return(picker, loop.DEAD, RETURN_TIMEOUT, held, db, cfg, t)
def misfit(db, cfg, t, who, *, ignore_only=False, check_return=True):
    return member_choice.misfit(open_return if check_return else None, member_free, loop.value, not_for, db, cfg, t, who, ignore_only=ignore_only)

def rest_until(db, cfg, who, now=None): return member_choice.rest_until(loop.value, db, cfg, who, now)
def record_rest(db, who, at=None): return member_choice.record_rest(loop.value, db, who, at)
def rest_reason(db, cfg, t, who, reservations=None, now=None):
    return member_choice.rest_reason(rest_until, loop.value, answered_own_task, hm, db, cfg, t, who, reservations, now)
def member_free(db, cfg, who, t, states, reservations):
    return member_choice.member_free(rest_until, running, side_running, loop.external, db, cfg, who, t, states, reservations)
def preferred_free(db, cfg, t, states, reservations, who, *, rank_only=False, quota=None):
    return member_choice.preferred_free(misfit, member_free, db, cfg, t, states, reservations, who,
                                        rank_only=rank_only, quota=quota)

picker = Picker(loop.value, hm, running, side_running, blocked, misfit, rest_reason,
                lambda *a, **kw: preferred_free(*a, **kw), loop.TELL)
pick = picker.pick

def continues_work(db, t, who): return member_choice.continues_work(last_task, db, t, who)

_handoff = WorkHandoff(
    program=__file__, team=lambda: team(), data=lambda: data(), folder=lambda: folder(), hm=lambda at: hm(at),
    hold=lambda *a: hold(*a), blocked=lambda *a, **k: blocked(*a, **k), misfit=lambda *a: misfit(*a),
    rest_reason=lambda *a: rest_reason(*a), preferred_free=lambda *a, **k: preferred_free(*a, **k),
    pick=lambda *a, **k: pick(*a, **k), rest_until=lambda *a, **k: rest_until(*a, **k), dead=lambda db: loop.dead(db),
    news=lambda *a: shuffle.news(*a), clear_idle_ok=lambda *a: loop.clear_idle_ok(*a),
    start_task=lambda *a: start(*a), give_task=lambda *a: give(*a), find_stop=lambda *a: pending_stop(*a),
    stop_text=lambda *a: stop_instructions(*a), read_messages=lambda *a: messages(*a),
    mark_read=lambda *a: clear_messages(*a), task_details=lambda *a: describe(*a), format_command=lambda *a, **k: command(*a, **k),
    present_task=lambda *a: present(*a), ask_task=lambda *a: ask(*a), ended_waits=lambda *a: consume_untils(*a))
start, messages, clear_messages, pending_stop = _handoff.start, _handoff.messages, _handoff.clear_messages, _handoff.pending_stop
stop_instructions, present, ask, consume_untils = _handoff.stop_instructions, _handoff.present, _handoff.ask, _handoff.consume_untils
give, command, describe, next_task = _handoff.give, _handoff.command, _handoff.describe, _handoff.next_task

_work_reports = WorkReports(
    team=lambda: team(), data=lambda: data(), clock=lambda s: clock(s), hm=lambda at: hm(at),
    held=lambda *a: held(*a), record_rest=lambda *a: record_rest(*a), pick=lambda *a: pick(*a),
    continues_work=lambda *a, **k: continues_work(*a, **k),
    never_type=lambda *a: loop.never_type(*a), worth=lambda: loop.WORTH, file_path=lambda f: report_file(f),
    store_report=lambda *a: store(*a), drop_until=lambda *a, **k: drop_until(*a, **k), settle_report=lambda *a: settle(*a),
    context_limit=lambda *a: over_limit(*a), give=lambda *a: give(*a), messages=lambda *a: messages(*a))
checked, report, over_limit, settle = _work_reports.checked, _work_reports.report, _work_reports.over_limit, _work_reports.settle

_work_deferral = WorkDeferral(
    team=lambda: team(), data=lambda: data(), clock=lambda s: clock(s), hm=lambda at: hm(at),
    command=lambda *a, **k: command(*a, **k), checked=lambda *a, **k: checked(*a, **k), drop_until=lambda *a, **k: drop_until(*a, **k),
    pending_stop=lambda *a, **k: pending_stop(*a, **k), stop_instructions=lambda *a: stop_instructions(*a),
    max_age=lambda: loop.LATER, minutes=lambda s: loop.mins(s), session_of=lambda *a: loop.session_of(*a),
    log_anchor=lambda p: loop.log_anchor(p))
later, stop_msg, end_wait_msg, until = _work_deferral.later, _work_deferral.stop_msg, _work_deferral.end_wait_msg, _work_deferral.until

_admin_team, _admin_data = lambda: team(), lambda: data()
free = partial(lease_admin.free, _admin_team, _admin_data, lambda db, cfg: loop.machine_holds_state(db, cfg))
open_task = partial(lease_admin.open_task, _admin_team, _admin_data, lambda db, no: held(db, no))
pending_red_keep = task_answer.pending_red_keep

def take(who, machine, no, until):
    return lease_admin.take(team, data, clock, hold, hm, who, machine, no, until)

def free_task(who, no, why):
    return lease_admin.free_task(team, data, held, free_hint, drop_until, record_rest, loop.keep, loop.notice, who, no, why)

_answers = task_answer.TaskAnswers(
    team=_admin_team, data=_admin_data, checked=checked, start=start,
    routing=task_answer.AnswerRouting(partial(member_choice.occupied, picker, loop.DEAD, RETURN_TIMEOUT, held), misfit=misfit, blocked=blocked,
                                      member_free=member_free, not_for=not_for, observed_busy=observed_busy))
answer = _answers.answer

_editor = task_edit.TaskEditor(
    team=_admin_team, data=_admin_data, clock=lambda text: clock(text), whose=lambda name: whose(name),
    hold=lambda db, cfg, no, wants, until: hold(db, cfg, no, wants, until),
    describe=lambda db, t: describe(db, t))
change = _editor.change
add_batch = partial(task_batch.create, _editor)

show = partial(admin_read.show, _admin_team, _admin_data, lambda db, t: describe(db, t))

def status(source=None):
    s = team_status.status(
        team, data, partial(team_status.task_rows, blocked, misfit, member_free, preferred_free),
        lambda db: loop.dead(db),
        lambda *args: team_status.member_rows(loop.idle_ok_state, rest_until, loop.member_status, *args),
        lambda *args: team_status.machine_details(loop.busy_resources, loop.machine_holds_state, *args),
        lead_wake.LeadWake.status, loop.visible_lead_context, loop.shown, loop.cache_advice, source)
    s["loop"]["process"] = supervisor.observe(folder())
    if why := supervisor.failure(folder(), s["loop"]["beat"] or 0):
        s["loop"]["failure"] = why
    s["refresh"] = assistant_refresh.report(team_resize.restart_io(), shuffle._configured()) if source is None else {}
    return s

spans = partial(admin_read.spans, lambda db, t: is_look(db, t))
stats = partial(admin_read.stats, _admin_team, _admin_data, lambda db, cfg, now: spans(db, cfg, now), lambda now: hm(now))

def screen(s):
    return render_status(s, hm, loop.away_line(team(), s.get("idle_ok", {})))

# --- the command line
def _integration(): return integration.IntegrationIO(
    team, data, folder, loop.placed, team_launch.records, team_launch.owned, lambda who: team_resize.restart_integration(who))
_dispatch = DispatchBindings(
    init=lambda *a, **kw: init(*a, **kw), team=lambda *a, **kw: team(*a, **kw),
    folder=lambda *a, **kw: folder(*a, **kw), as_json=lambda *a, **kw: as_json(*a, **kw),
    show=lambda *a, **kw: show(*a, **kw), stats=lambda *a, **kw: stats(*a, **kw),
    status=lambda *a, **kw: status(*a, **kw), screen=lambda *a, **kw: screen(*a, **kw),
    config=lambda *a, **kw: config(*a, **kw), me=lambda *a, **kw: me(*a, **kw),
    next_task=lambda *a, **kw: next_task(*a, **kw), report=lambda *a, **kw: report(*a, **kw),
    answer=lambda *a, **kw: answer(*a, **kw), take=lambda *a, **kw: take(*a, **kw),
    until=lambda *a, **kw: until(*a, **kw), free_hint=lambda *a, **kw: free_hint(*a, **kw),
    free_task=lambda *a, **kw: free_task(*a, **kw), open_task=lambda *a, **kw: open_task(*a, **kw), data=lambda *a, **kw: data(*a, **kw),
    held=lambda *a, **kw: held(*a, **kw), free=lambda *a, **kw: free(*a, **kw),
    out=lambda *a, **kw: out(*a, **kw), idle_ok=lambda *a, **kw: idle_ok(*a, **kw),
    hold_machine=lambda *a, **kw: hold_machine(*a, **kw), later=lambda *a, **kw: later(*a, **kw),
    stop_msg=lambda *a, **kw: stop_msg(*a, **kw), end_wait_msg=lambda *a, **kw: end_wait_msg(*a, **kw),
    add_batch=lambda *a, **kw: add_batch(*a, **kw),
    change=lambda *a, **kw: change(*a, **kw), whose=lambda *a, **kw: whose(*a, **kw),
    parser=lambda *a, **kw: parser(*a, **kw), do=lambda *a, **kw: do(*a, **kw),
    terminal_text=lambda *a, **kw: terminal_text(*a, **kw), plugin_run=lambda *a, **kw: machine_plugins.run(*a, **kw),
    start_team=lambda who: team_start.start(who, team, data, write),
    request_stop=lambda *a, **kw: supervisor.request_stop(*a, **kw), supervisor_run=lambda *a, **kw: supervisor.run(*a, **kw),
    run_failed=lambda *a: supervisor.failed(*a),
    beside=lambda *a, **kw: dash.beside(*a, **kw), watch=lambda *a, **kw: dash.watch(*a, **kw),
    loop_run=lambda *a, **kw: loop.run(*a, **kw), last_rounds=lambda *a, **kw: loop.last_rounds(*a, **kw),
    timed_run=lambda *a, **kw: timed.run(*a, **kw), save=lambda *a, **kw: loop.save(*a, **kw),
    compact=lambda who: lead_wake.request_compact(who), checkpoint=lambda who, name: loop.checkpoint(whose, who, name),
    mode=lambda *a, **kw: loop.mode(*a, **kw), wait=lambda *a, **kw: loop.wait(*a, **kw),
    short=lambda *a, **kw: loop.short(*a, **kw), told=lambda *a, **kw: loop.told(*a, **kw),
    notice_session=lambda who: lead_wake.notice_session(who),
    nothing_new=lambda: undelivered.nothing_new(data, team, hm),
    read_notices=lambda *a, **kw: lead_wake.LeadWake.read_notices(*a, **kw), mark_read=lambda *a, **kw: lead_wake.LeadWake.mark_read(*a, **kw),
    placed=lambda *a, **kw: loop.placed(*a, **kw), team_back=lambda *a, **kw: team_resize.back(*a, **kw),
    team_recover=lambda *a: integration_restart.recover(team_resize.restart_io(), shuffle._configured, *a),
    team_set=lambda *a, **kw: team_resize.team_set(*a, **kw), team_add=lambda *a, **kw: team_start.add_member(team, data, write, *a, **kw),
    team_plan=lambda *a, **kw: shuffle.plan(*a, **kw), team_apply=lambda *a, **kw: shuffle.apply(*a, **kw),
    team_reshuffle=lambda *a, **kw: shuffle.reshuffle(*a, **kw), task_owner=lambda *a, **kw: task_store.owner(*a, **kw),
    team_integrate=lambda *a: integration.run(_integration(), *a), now=lambda *a, **kw: time.time(*a, **kw),
    whole=lambda *a, **kw: whole(*a, **kw), program=lambda: os.path.abspath(__file__),
    chat_run=lambda *a, **kw: _chat_run(*a, **kw),
    lead_reset=lambda *a: lead_wake.reset_commands(*a),
    remote=partial(remote.serve, _handoff, _work_reports),
    idle_confirm=lambda who, ident: loop_session.idle_confirm(data, team, who, ident),
    remote_answer=partial(remote.answer, _handoff, _work_reports, lambda *a: loop.log(*a)),
)


def _chat_run(db, cfg, who, op, **kw):
    from engine import chat
    return chat.run(db, cfg, who, op, **kw)

me = partial(dispatch.me, _dispatch)

def parser():
    return build_parser(__doc__)

do = partial(dispatch.do, _dispatch)

def as_json(x): return json.dumps(x, indent=1, ensure_ascii=False)

main = partial(dispatch.main, _dispatch)

def _tell_refresh(db, who, text):
    now = time.time()
    loop.keep(db, [notice("NOW", f"refresh {who} {now}", who, None, text, "lead")], now)

def _bind_entry_points():
    loop.bind(LoopBindings(
        team=lambda: team(), data=lambda: data(), folder=lambda: folder(), program=lambda: __file__, write=lambda cfg: write(cfg),
        hm=lambda *a, **k: hm(*a, **k), pick=lambda *a, **k: pick(*a, **k), misfit=lambda *a, **k: misfit(*a, **k),
        blocked=lambda *a, **k: blocked(*a, **k), no_machine=lambda *a, **k: no_machine(*a, **k), rest_until=lambda *a, **k: rest_until(*a, **k),
        member_free=lambda *a, **k: member_free(*a, **k), pending_stop=lambda *a, **k: pending_stop(*a, **k),
        continues_work=lambda *a, **k: continues_work(*a, **k), drop_until=lambda *a, **k: drop_until(*a, **k),
        command=lambda *a, **k: command(*a, **k), checked=lambda *a, **k: checked(*a, **k), picker=picker, integration=lambda: _integration(),
        refresh_member=lambda: member_refresh.step(team_resize.restart_io(), shuffle._configured(), _tell_refresh, lambda text: loop.log(time.time(), text)),
    ))
    dash.bind(dash.DashboardSource(
        team=lambda: team(), status=lambda source: status(source),
        refresh_failed=lambda db: assistant_refresh.failures(db, team_resize.restart_io(), team()),
        placed=lambda cfg, db: loop.placed(cfg, db), log=lambda at, text: loop.log(at, text),
        hm=lambda at: hm(at), quota=lambda: loop.QUOTA, cadence=lambda: loop.EVERY,
    ))
    lead_wake.bind(lead_wake.LeadSource(
        data=lambda: data(), team=lambda: team(), program=lambda: __file__,
        probe=lambda pane, seat: loop.claude(pane, seat), log=lambda at, text: loop.log(at, text),
        notice_age=lambda cfg: loop.summary_wait(cfg), beat_age=lambda: loop.DEAD,
        refresh_checkin=loop.refresh_checkin, command=command,
        refresh_launch=lambda: (team_launch, team_resize._alone),
        report_notices=lambda db, cfg, now: loop.keep(db, loop.of_reports(db, cfg, now), now),
    ))
    shuffle.bind(shuffle.ShuffleSource(
        data=lambda: data(), faults=lambda cfg: faults(cfg), missed=lambda db, old, cfg: missed(db, old, cfg),
        team=lambda: team(), write=lambda cfg, *name: write(cfg, *name),
        invalidate_models=lambda db, old, cfg: loop.invalidate_models(db, old, cfg),
        placed=lambda cfg, *db: loop.placed(cfg, *db), remember_server=lambda db, cfg: loop.remember_server(db, cfg),
        external=lambda member: loop.external(member), pin=lambda session: loop.pin(session),
        tops=lambda seat: loop.tops(seat), clear_messages=lambda db, who: clear_messages(db, who),
        misfit=lambda db, cfg, task, who: misfit(db, cfg, task, who),
    ))

if __name__ == "__main__":
    previous = loop._source, dash._source, lead_wake._source, shuffle._source
    _bind_entry_points()
    try:
        if sys.argv[1:] == ["_remote_connector"]:
            try:
                remote.connect()
            except (No, OSError, ValueError) as error:
                sys.exit(f"connector stopped: {error}")
        elif len(sys.argv) == 6 and sys.argv[1] == "_supervisor":
            _, _, where, lock, token, timing = sys.argv
            supervisor.supervise(where, os.path.abspath(__file__), int(lock), token, supervisor.Timing(**json.loads(timing)))
        elif len(sys.argv) == 6 and sys.argv[1] == "_engine":
            _, _, where, lock, beat, recovery = sys.argv
            os.environ["ENG_DIR"] = where
            try:
                loop.engine_child(int(lock), int(beat), json.loads(recovery))
            except Exception as e:
                supervisor.failed(where, f"{type(e).__name__}: {e}")
                raise
        else:
            main(sys.argv[1:])
    finally:
        loop.bind(previous[0]); dash.bind(previous[1]); lead_wake.bind(previous[2]); shuffle.bind(previous[3])
else:
    _bind_entry_points()
