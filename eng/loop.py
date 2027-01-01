"""The AEM loop looks at every member every 15 seconds, reminds it, has it cleared, tells the lead what it must know.
Dry, as it starts: it types into no window and only says what it would type. Live: it types only what line() makes."""
import ctypes, glob, json, os, re, signal, subprocess, sys, threading, time, uuid
from datetime import datetime
from functools import partial

from agents import embedded, adapters, agy_model, claude_probe, claude_transcript, member_probe
from agents.claude_probe import ProcessInfo, pin, process_started, sessions
from agents.claude_transcript import _is_compact_user
from agents.member_probe import external, is_agy
from domain.clock import ClockTime, QuietWindow, mins, wait_time
from domain.idle_cache import DEFAULT_TOKENS
from domain.member import rank_order
from domain.notice import notice
from engine import member_placement, model_cache, team_observation
from engine.model_cache import model_config
from engine import checks as project_checks, pane, send
from engine.checks import parse_check_output
from engine.checkpoint import Checkpoint
from engine.commands import _run_cmd, asked
from engine.delivery import Clear, Delivery
from engine import embedded_runtime, host_power, integration, loop_runtime, loop_session, round_delivery, round_support, team_round
from engine import async_dispatch, chat_delivery, job_process, usage
from engine import eligibility, member_context, ready_assignment, task_alerts
from engine.member_context import (answer_started, group_cache_ttl, cache_left, external_clear_blocked,
                                   _emit_clear, record_clear_context, clear_progressed)
from engine.member_decisions import Context, Member as MemberDecision, Timing
from engine import idle_rotation
from engine.reservations import Reservations
from engine.task_alerts import in_quiet_time
from engine.checkins import Checkins
from engine.free_members import FreeMembers, busy_with_work, waits_for_task
from engine.idle_holds import (
    _drop_busy_batch, clear_idle_ok, clear_machine_hold, drop_busy_notices, idle_ok_state,
    machine_holds_state, of_machine_holds as emit_machine_holds,
)
from engine.idle_status import IdleStatus, deferred_tasks_summary, unblock_hint
from engine.jam_detection import JamDetection, find_queues as scan_queues, ps_secs
from engine.job_runner import JobRunner
from engine.logs import log_anchor, scan_log, scan_tracked
from engine.progress import reporting
from engine.round_support import shown
from store import loop_activity, loop_notices, loop_tasks
from store.machines import MachineRepo
from store.state import discard, value
from views.timed import terminal_text

import lead_wake, window


_source = None

def bind(source):
    global _source
    _source = source

EVERY = 15                      # seconds between two rounds
REMIND, TELL = 120, 300         # a member is idle for so long: remind it, tell the lead
SETTLE = 300                    # after aem save, the turn must end within so long to clear
STUCK = 1500                    # busy, but nothing written for so long
LATER = 1800                    # what can wait is told after so long (oldest batch item), without limits.lead_summary_minutes
FREE_WAIT = 300                 # a free member waited so long and only the lead can give it work (5 min default)
FREE_AGAIN = 1200               # a free member is told again after so long at the earliest, and only with new options (20 min default)
UNBLOCK_SOON = 900              # a task or look becomes free for a member within so long
ONLY_SOON = 1200                # 20 min: skip idle-ok task hint if an --only member is free or gets free within this
SOON = 180                      # another running task is due within so long: wait for it once
LEAD_QUIET = 180                # the lead added or edited tasks within so long: wait one round
DEAD = 180                      # no good round for so long: the loop doesn't run
CACHE_ENDS, WORTH = 600, 100_000        # an idle member's cache ends within so long, and its context is worth it
IDLE_CLEAR, IDLE_CONTEXT = 600, DEFAULT_TOKENS
QUOTA = 5                       # percent
SEND_TIMEOUT = 30               # seconds to wait for a member's send command
CHECK_EVERY = 60                # default seconds between runs of a project check
CHECK_TIMEOUT = 10              # default seconds to wait for a project check
CHECK_TTL = 300                 # a check's last good busy answer counts for at most 5 minutes
CHECK_REPEAT = 1200             # unchanged project check line repeats every 20 minutes
CHECK_BUSY_FREE = 600           # free for 10 minutes and busy again starts a new busy summary
P1_MACHINE_STUCK = 600          # a P1 task stuck on a busy machine for 10 minutes escalates to NOW
TIMED_MACHINE_WARN = 300        # 5 minutes before a timed task's start, warn NOW if blocked by a machine
TIMER_MIN = 300                 # waits of 5 minutes or shorter stay untouched
PREPARE_DEFAULT = 5             # default minutes before a timed task to prepare a member
CHECKIN_LINES = 15              # at most so many lines in one consolidated check-in
QUEUE_WAIT = 300                # a lockf process without a child waits for so long
WAIT_ROUNDS, WAIT_MOSTLY = 20, 16       # not busy in 16 of the last 20 minute-spaced observations with a task
SPIN_WINDOW, SPIN_TURN, SPIN_TURNS = 900, 30, 10        # >10 turns under 30s in 15 min with large context
BOTTLE = 900                    # a READY task of priority 1 or 2 that only busy members may take, for so long
SAME_REPORT = 300               # the same report again within so long is told once
ROUNDS_KEEP = 2000              # lines kept in rounds.log
ME = uuid.uuid4().hex           # this program, among several aem wait
NEXT, SAVE, CLEAR, RENAME, COMPACT = "next", "save", "clear", "rename", "compact"
STOP, LATER_CMD, END_WAIT, RESTART = "stop", "later", "end-wait", "restart"
ALLOWED = (NEXT, SAVE, CLEAR, RENAME, COMPACT, STOP, LATER_CMD, END_WAIT)
COMMANDS = ("state", "send", "answer_send", "restart")      # of a member. {pane} in them is its pane
TIMED_WAKE = "timed wake "


line = partial(team_observation.line, lambda: ALLOWED, RENAME, lambda: _source.team(),
               lambda: _source.program(), lambda: _source.folder())
describe_line = partial(team_observation.describe_line, lambda what, who: line(what, who))

_terminal = lambda cfg, *words: window.run(cfg, *words)
agy_state = partial(member_probe.agy_state, _terminal, folder=lambda: _source.folder())
codex_state = partial(member_probe.codex_state, _terminal, folder=lambda: _source.folder() if _source is not None else None)
live_lead_panes = partial(team_observation.live_lead_panes, _terminal)
_live_lead_panes = lambda cfg, server: live_lead_panes(cfg, server)
_claude = lambda pane, seat: claude(pane, seat)
_observation = adapters.ProbeIO(_terminal, _claude, {"agy": lambda cfg, pane: agy_state(cfg, pane),
                                               "codex": lambda cfg, pane: codex_state(cfg, pane)})
read_lead_context = partial(team_observation.read_lead_context, _live_lead_panes, _observation)
visible_lead_context = partial(team_observation.visible_lead_context, _live_lead_panes)
look = pane_look = partial(member_probe.look, _observation, lambda: _source.team(), lambda command: asked(command))
_sessions = lambda seat: sessions(seat)
tops = partial(claude_probe.tops, _sessions)
needs_pane = partial(member_placement.needs_pane, COMMANDS)
_needs_pane = lambda m: needs_pane(m)
numbered = partial(member_placement.numbered, _needs_pane)
_seats = lambda cfg: window.seats(cfg)
signs = partial(member_placement.signs, _seats, lambda seat: tops(seat), lambda seat: window.carriers(seat))
placed = partial(member_placement.placed, lambda: _source.data(), lambda cfg: signs(cfg), lambda s: pin(s), _needs_pane, COMMANDS)
session_of = partial(member_placement.session_of, lambda cfg: placed(cfg), _seats, _claude, lambda m, seat: look(m, seat))
claude = partial(claude_probe.claude, _sessions, lambda pane, s: model_process(pane, s), lambda file: last_step(file),
                 started=lambda pid: process_started(pid), folder=lambda: _source.folder() if _source is not None else None)
model_process = partial(claude_probe.model_process, lambda pid: process_started(pid))
_model_config = lambda m: model_config(m)
retain_models = partial(model_cache.retain_models, _model_config)
invalidate_models = partial(model_cache.invalidate_models, _model_config)
last_step = partial(claude_transcript.last_step, lambda r, content: _is_compact_user(r, content), lambda: (SPIN_WINDOW, SPIN_TURN))


# --- the rules
def judge(db, cfg, states, now):
    return task_alerts.judge(db, cfg, states, now, of_reports, of_time, (of_machine_holds, of_p1_busy, of_timed_machine),
                             (of_bottleneck, prepare_timed), of_out_member, of_member, never_type, assign_ready, cache_advice, STUCK)

def assign_ready(db, cfg, states, now):
    candidates = {}
    for who in sorted(states):
        member = _member(db, cfg, who, states[who], now, None)
        if member.wakeable():
            candidates[who] = None
        elif (wait := member.side_wait()):
            candidates[who] = wait["id"]
    return ready_assignment.plan(_source.picker, db, cfg, states, candidates, now)

def of_reports(db, cfg, now=None): return task_alerts.of_reports(db, cfg, now, SAME_REPORT)
def of_time(db, now, tell): return task_alerts.of_time(db, now, tell, _source.hm)
def of_p1_busy(db, cfg, now, tell):
    return task_alerts.of_p1_busy(db, cfg, now, tell, busy_resources, machine_holds_state, waits_for_task, P1_MACHINE_STUCK)
def of_timed_machine(db, cfg, now, tell):
    return task_alerts.of_timed_machine(db, cfg, now, tell, busy_resources, machine_holds_state, waits_for_task, _source.no_machine, _source.hm, TIMED_MACHINE_WARN)
def of_bottleneck(db, cfg, states, now, tell):
    return task_alerts.of_bottleneck(db, cfg, states, now, tell, _source.member_free, _source.no_machine, _source.blocked, _source.misfit, BOTTLE)

def never_type(db, who, state, allow_shell=False, what=None, answer=False, stop_key=None, target=None):
    return eligibility.never_type(db, who, state, allow_shell, what, answer, stop_key, _source.team, _source.pending_stop, target)
def can_type_ctx(m): return eligibility.can_type_ctx(m)
def uses_send(m, what): return eligibility.uses_send(m, what)
def agy_ready(who, cfg, member, idle=True):
    return eligibility.agy_ready(who, cfg, member, idle, _source.data, _source.team, window.server, window.run, placed, look)
def _blocked_except_time(db, cfg, t): return eligibility._blocked_except_time(db, cfg, t, _source.no_machine)
def _can_reserve(db, cfg, states, t, w): return eligibility._can_reserve(db, cfg, states, t, w, _source.misfit, never_type)
def prepare_timed(db, cfg, states, now, tell):
    Reservations(_blocked_except_time, _can_reserve, _source.rest_until, _source.member_free, never_type, external,
                 uses_send, describe_line, _source.hm, PREPARE_DEFAULT).prepare(db, cfg, states, now, tell)

def group_idle_limit(cfg, who): return member_context.group_idle_limit(cfg, who, IDLE_CONTEXT)
def direct_clear_report(db, who, s, now): return member_context.direct_clear_report(db, who, s, now, SETTLE)
def keeps_context(db, cfg, who): return member_context.keeps_context(db, cfg, who, _source.misfit)
def save_problem(db, who, saved, s, now): return member_context.save_problem(db, who, saved, s, now, SETTLE, LATER)
def may_clear(saved, s, now, db=None, who=None): return member_context.may_clear(saved, s, now, db, who, SETTLE, LATER)
def _checkpoint(): return Checkpoint(can_type_ctx, never_type, may_clear, _source.command, _source.hm)
def cache_advice(*args): return _checkpoint().advice(*args)
def checkpoint(whose, lead, name):
    return _checkpoint().request(_source.data, _source.team, whose, placed, dead, time.time(), lead, name)
def _defer_task(db, who, tid, timer_end, state_file, now):
    member_context._defer_task(db, who, tid, timer_end, state_file, now, _source.drop_until, _source.hm)

def _member(db, cfg, who, s, now, tell, assignments=None):
    timing = Timing(REMIND, TELL, STUCK, QUOTA, TIMER_MIN, WORTH, CACHE_ENDS, IDLE_CLEAR)
    context = Context(can_type_ctx, group_idle_limit, direct_clear_report, save_problem, may_clear, _emit_clear,
                      keeps_context, idle_ok_state, lambda member: idle_rotation.review(member, _delivery()))
    return MemberDecision(db, cfg, who, s, now, tell, timing, context, never_type, external, uses_send, describe_line,
                          _source.pending_stop, _source.pick, _source.continues_work, _source.hm, assignments)
def of_member(db, cfg, who, s, now, tell, assignments=None): _member(db, cfg, who, s, now, tell, assignments).decide()
def of_out_member(db, cfg, who, s, now, tell): _member(db, cfg, who, s, now, tell).out()


# --- jam detection: lockf queues, mostly-waiting members, short-turn spinning
def assign_side(db, cfg, who, now):
    return ready_assignment.plan(_source.picker, db, cfg, value(db, "states") or {},
                                 {who: ready_assignment.JAM_SIDE}, now).get(who)


_jams = JamDetection(lambda cfg: find_queues(cfg), lambda *a, **k: _source.pick(*a, **k), assign_side, lambda *a: log(*a),
                     lambda m: external(m), lambda *a, **k: never_type(*a, **k), NEXT,
                     WAIT_ROUNDS, WAIT_MOSTLY, WORTH, SPIN_TURNS, SPIN_TURN, SPIN_WINDOW)
of_jams = _jams.of_jams
def find_queues(cfg, min_age=QUEUE_WAIT): return scan_queues(cfg, min_age, ps_secs)
def of_machine_holds(db, cfg, now, tell): return emit_machine_holds(db, cfg, now, tell, _source.hm, machine_holds_state)

_free = FreeMembers(lambda: _source.team(), lambda at: _source.hm(at), lambda *a: _source.pick(*a),
                    lambda *a, **k: _source.misfit(*a, **k), lambda *a: _source.blocked(*a), lambda *a: _source.rest_until(*a),
                    lambda m: external(m), lambda *a, **k: never_type(*a, **k), lambda *a: no_fit(*a),
                    lambda *a, **k: option_fits(*a, **k), NEXT, TELL, UNBLOCK_SOON, ONLY_SOON)
coming_free_soon, actionable_tasks, of_idle_ok_tasks = _free.coming_free_soon, _free.actionable_tasks, _free.of_idle_ok_tasks
free_members_info, option_fits, no_fit = _free.free_members_info, _free.option_fits, _free.no_fit
assignable_ready_count, thin_list_info, free_lacks_decision = _free.assignable_ready_count, _free.thin_list_info, _free.free_lacks_decision
def member_free_within(db, states, who, now, horizon=ONLY_SOON, cfg=None): return _free.member_free_within(db, states, who, now, horizon, cfg)

_status = IdleStatus(lambda at: _source.hm(at), lambda *a, **k: _source.pick(*a, **k), lambda *a: _source.rest_until(*a), lambda *a: no_fit(*a), REMIND)
away_line, member_status = _status.away_line, _status.member_status
def plain(db, cfg, who, s, now=None): return member_status(db, cfg, who, s, now)[0]

summary_wait = lambda cfg: cfg.get("limits", {}).get("lead_summary_minutes", LATER / 60) * 60
_checkins = Checkins(
    lambda *a: log(*a), lambda n: line_of(n), lambda *a: in_quiet_time(*a),
    lambda *a: free_members_info(*a), lambda *a: thin_list_info(*a),
    lambda *a: free_lacks_decision(*a), lambda *a: actionable_tasks(*a), lambda *a: of_idle_ok_tasks(*a),
    lambda *a: deferred_tasks_summary(*a), lambda *a: unblock_hint(*a), lambda *a: away_line(*a),
    lambda *a: decide_notify(*a), lambda *a: format_checkin(*a),
    FREE_WAIT, FREE_AGAIN, lambda cfg: summary_wait(cfg), LEAD_QUIET, SOON, SETTLE, CHECKIN_LINES, SAVE, CLEAR)
free_timings, collect_batch, decide_notify = _checkins.free_timings, _checkins.collect_batch, _checkins.decide_notify
format_checkin, checkin = _checkins.format_checkin, _checkins.checkin
refresh_checkin = _checkins.refresh


_data, _team, _folder = lambda: _source.data(), lambda: _source.team(), lambda: _source.folder()
last_rounds, log = partial(round_support.last_rounds, _folder), partial(round_support.log, _folder)
line_of = partial(round_support.line_of, _team, uses_send, lambda what, who: describe_line(what, who))
keep = partial(round_support.keep, lambda at, text: log(at, text), lambda n: line_of(n))
remember_server = remember_tmux = partial(round_support.remember_server, lambda cfg: window.server(cfg), numbered)
timed_notice = partial(round_support.timed_notice, _team, lambda db, ns, now: keep(db, ns, now), TIMED_WAKE)
machine_blocked = partial(round_support.machine_blocked, lambda *args: _source.no_machine(*args))
_runner = lambda: JobRunner(_folder(), timed_notice, machine_blocked)
run_timed = partial(loop_runtime.run_timed, _runner, _data, _team, lambda *args: scan_log(*args))
read_timer = partial(round_support.read_timer, lambda *args, **kw: window.screen_timer(*args, **kw))

def log_round(db, cfg, states, acts_found, d, out, now):
    return round_support.log_round(_folder, _source.rest_until, _source.blocked, _source.misfit, ROUNDS_KEEP, db, cfg, states, acts_found, d, out, now)


process_notice = partial(round_support.process_notice, TIMED_WAKE)

def _planner():
    return team_round.Planner(team_round.PaneWatch(_team, numbered, needs_pane),
                              team_round.Rules(judge, of_jams, collect_batch, checkin), keep, log,
                              partial(job_process.apply, process_notice))

def _dispatcher():
    return round_delivery.Dispatcher(round_delivery.Gate(_data, _team, signs, placed), uses_send, prepare_send, run_send, act, keep)


def _adapter(identity, generation):
    probes = dict(server=window.server, seats=window.seats, context=read_lead_context,
                  timer=read_timer, model=partial(agy_model.reading, _terminal), processes=job_process.observe, queues=find_queues)
    return embedded.service(look, lead_wake.deliver_line, invoke_send, lambda: os.path.abspath(_source.program()),
                            _folder, identity=identity, generation=generation, probes=probes, reporting=reporting)


_service = partial(embedded_runtime.active, _data, _folder, _adapter)


def _build_round(channel, workers=None):
    read = channel.probe
    dispatcher = async_dispatch.dispatcher(workers, _dispatcher(), channel, _delivery, _pane, _look_for_send, invoke_send)
    inbox = chat_delivery.InboxRound(dispatcher, lead_wake.LeadWake().step, _source, placed,
                                     window.server, window.seats, look, lead_wake._observe,
                                     lead_wake.deliver_line, channel, worker=workers)
    return team_round.Round(
        data=_data, team=_team, write=lambda cfg: _source.write(cfg),
        observer=team_round.Observer(read("server"), read("seats"), numbered, lambda cfg, old: placed(cfg, placement=old), look,
                                     read("context"), read("timer"), read("model"),
                                     read("processes"), channel.observe, read("queues")),
        plugins=team_round.MachinePlugins(_team, _folder),
        checks=team_round.ProjectChecks(due_checks, check_input, run_checks, apply_checks),
        recorder=team_round.Recorder(_team, DEAD, SETTLE), planner=_planner(), dispatcher=inbox,
        wake_lead=lambda *seen: (inbox.wake(*seen), _source.refresh_member()), log=log_round)


def one_round(): return embedded_runtime.one_round(_service, _build_round, sample_usage)


_start_observation = partial(embedded_runtime.start_observation, lambda *args: _build_round(*args),
                             lambda now: sample_usage(now), _data, lambda *args: keep(*args))
sample_usage = partial(usage.sample_or_log, _data, _team, lambda *args: log(*args))


def _delivery():
    clear = Clear(clear_progressed, direct_clear_report, may_clear, record_clear_context, _defer_task, TIMER_MIN)
    return Delivery(clear, _source.team, _source.folder, _source.program(), _source.hm, line, describe_line, never_type,
                    clear_idle_ok, log, line_of, TELL, TIMED_WAKE, _source.pick, SETTLE)


def prepare_send(db, cfg, s, key):
    return send.prepare_send(db, cfg, s, key, _delivery())

def invoke_send(cmd, text, timeout=None, retry_busy=False):
    return send.invoke_send(cmd, text, SEND_TIMEOUT if timeout is None else timeout, retry_busy, _run_cmd)

_look_for_send = lambda m, seat: look(m, seat if external(m) else window.seats(_team()))


def run_send(job, now, typed_acts=None):
    return send.run_send(job, now, typed_acts, _delivery(), _source.data, placed, agy_ready, _look_for_send, pane_look,
                         invoke_send, keep)


def _pane():
    return pane.Pane(window.server, window.seats, look, external, lead_wake.deliver_line, lead_wake.restore_member_input,
                     WORTH, CACHE_ENDS, REMIND)


def act(db, cfg, seat, s, key): return pane.act(db, cfg, s, key, _delivery(), _pane())


def due_checks(checks, saved, now): return project_checks.due_checks(checks, saved, now, CHECK_EVERY)
def check_input(db, cfg, states, now): return project_checks.check_input(db, cfg, states, now, machine_holds_state)
def run_one_check(check, stdin_text): return project_checks.run_one_check(check, stdin_text, _run_cmd, CHECK_TIMEOUT)
def run_checks(due, payload): return project_checks.run_checks(due, payload, run_one_check)
def busy_resources(db, cfg, now=None): return project_checks.busy_resources(db, cfg, now, CHECK_TTL)

def apply_checks(db, cfg, results, now):
    return project_checks.apply_checks(db, cfg, results, now, machine_holds_state, _drop_busy_batch,
                                       parse_check_output, CHECK_TTL, CHECK_REPEAT, CHECK_BUSY_FREE)


save = partial(loop_session.save, _data, _team, _folder, lambda name, who: _source.command(name, who),
               lambda line, file: _source.checked(line, file), lambda cfg, who: session_of(cfg, who), LATER)
check_loop_lock = partial(loop_runtime.check_loop_lock, _folder)
round_failed = partial(loop_runtime.round_failed, lambda at, text: log(at, text))
_round, _timed = lambda: one_round(), lambda now, runner: run_timed(now, runner)
run_events = partial(loop_runtime.run_events, _team, CHECK_TTL, lambda lock: check_loop_lock(lock), lambda *args: _start_observation(*args),
                     _timed, lambda error: round_failed(error), lambda: host_power.Inhibitor(lambda msg: log(time.time(), msg)),
                     partial(host_power.record_gap, _data, lambda db, ns, now: keep(db, ns, now)))


def run(rounds=None, every=EVERY, *, lock=None, progress=None):
    return loop_runtime.run(_team, _folder, _runner, run_events, check_loop_lock, _round, _timed, round_failed,
                            rounds, every, lock=lock, progress=progress, service=_service)


engine_child = partial(loop_runtime.engine_child, _data, lambda db, ns, now: keep(db, ns, now), lambda **kw: run(**kw),
                       startup=lambda: integration.startup(_source.integration(), log, keep))
mode = partial(loop_session.mode, _data, _team, _folder, lambda: _source.program(), lambda cfg: placed(cfg),
               lambda cfg: window.seats(cfg), lambda m, seat: look(m, seat), external, lambda cfg: window.server(cfg), numbered)
wait = partial(loop_session.wait, _data, _team, ME, DEAD, summary_wait, lambda db, ns, now: keep(db, ns, now),
               lambda db, cfg, now: of_reports(db, cfg, now), refresh_checkin)
told = partial(loop_session.told, _data, ME)
short = partial(loop_session.short, _data, _team, _folder, lambda n: line_of(n), idle_ok_state, away_line)
dead = partial(loop_session.dead, DEAD)
