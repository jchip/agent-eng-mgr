"""Recheck the pane and task under the writer lock before guarded typing."""
from dataclasses import dataclass
import time
from typing import Callable

from agents.session_delivery import CHANGED, UNCERTAIN, Changed
from agents.terminal_observe import name as terminal_name
from domain.idle_cache import WAIT_COMPACT, request_deadline
from domain.notice import notice
from domain.values import ActionKind as Action, FixedLine
from store import loop_activity, loop_notices, loop_tasks
from store.queue import running, side_running
from store.state import SERVER_PIN, value
from . import embedded_runtime, idle_rotation, ready_assignment, side_wait
from .delivery import previous, reopen_boundary
from .eligibility import wake_target


@dataclass(frozen=True)
class Pane:
    server: Callable
    seats: Callable
    look: Callable
    external: Callable
    type_line: Callable
    restore: Callable
    worth: int
    cache_ends: int
    remind: int
    prepare: Callable = None


@dataclass(frozen=True)
class Typing:
    cfg: dict
    state: dict
    fresh: dict
    notice: dict
    now: float
    info: object
    trouble: Callable


def act(db, cfg, s, key, flow, pane):
    """Types what this notice says, once. Returns what the lead must know about it: a list of notices."""
    n, now = dict(loop_notices.by_key(db, key)), time.time()
    who, what, m = n["member"], n["types"], cfg["members"][n["member"]]
    timed = key.startswith(flow.timed_wake)
    managed = m.get("manage_context")
    if n["id"] <= reopen_boundary(db, n) or not idle_rotation.permits(db, cfg, who, s, now, what, key):
        return []
    if not ready_assignment.matches(db, cfg, n, flow.pick):
        return []
    if managed and key.startswith(side_wait.PREFIX):
        return []
    if timed and ((value(db, "timed_wakes") or {}).get(who) != key or m.get("send")):
        return []
    answering = key.startswith("answer ")
    if answering and not loop_activity.answer_unread(db, n):
        return []                                       # act() keeps the lock, so this holds until Enter

    def trouble(why, tkey=None):
        text = f"{why}. It should get \"{flow.describe(what, who)}\": {n['text']}"
        return [notice("NOW", tkey or f"not typed {key}", who, n["task"], text, "lead")]
    if n["typed"]:
        if answering:
            if (now - n["typed"] >= pane.remind and loop_activity.answer_for(db, n["task"], who)["state"] == "ANSWER"):
                return trouble(f"not typed again, it came at {flow.hm(n['typed'])}")
            return []
        if what == Action.COMPACT or key.startswith(("remind ", side_wait.PREFIX, idle_rotation.RESUME)):
            return []
        if now - n["typed"] < flow.tell or (what == Action.CLEAR and flow.clear.progressed(db, n)):
            return []
        return trouble(f"typed at {flow.hm(n['typed'])}, and nothing came of it")
    if pane.external(m):
        return trouble("AEM types only to Claude Code")
    before = None if key.startswith((side_wait.PREFIX, idle_rotation.SAVE, idle_rotation.CLEAR, idle_rotation.RESUME)) else previous(db, n, Action.CLEAR)
    stop_key = key if what == Action.STOP and key.startswith("hold-stop ") else None
    if before and not timed and not stop_key and what not in (Action.RENAME, Action.COMPACT):
        tkey = f"not typed save {who} {int(before)}" if what == Action.SAVE else None
        return trouble(f"not typed again, it came at {flow.hm(before)}", tkey=tkey)
    if not flow.safe_path():
        return trouble("path has unsupported characters")
    srv, want = pane.server(cfg), value(db, SERVER_PIN)
    if who in cfg.get("numbered", [who]) and (not srv or srv != want):
        return trouble(f"{terminal_name(cfg)} restarted, confirm the panes with aem config or aem team apply")
    return _recheck(db, cfg, s, n, now, flow, pane, stop_key, trouble)


def _recheck(db, cfg, s, n, now, flow, pane, stop_key, trouble):
    who, what, key = n["member"], n["types"], n["key"]
    m = cfg["members"][who]
    timed = key.startswith(flow.timed_wake)
    allow_shell = (s.get("state") == "shell"
                   and (what in (Action.COMPACT, Action.LATER_CMD, Action.END_WAIT)
                        or (what == Action.NEXT
                            and ((n["key"].startswith("next ") and not running(db, who) and now - s["since"] >= flow.tell)
                                 or n["key"].startswith(("side ", "until "))))))
    again = pane.look(m, pane.seats(cfg))
    want_state = "shell" if allow_shell else "idle"
    if (not again.get("session") or [again.get(k) for k in ("state", "session")] != [want_state, s.get("session")]
            or again["since"] != s["since"] or again.get("_continuation") != s.get("_continuation")):
        return []                                       # it does something now
    if not idle_rotation.permits(db, cfg, who, again, time.time(), what, key):
        return []
    others = ({o["name"] for i, o in cfg["members"].items() if i != who}
              | {i for i in cfg["members"] if i != who} | set(cfg["meta"].get("lead", [])))
    mine_old = set(loop_activity.old_names(db, who))
    for name in [again.get("name"), *(step["name"] for step in again.get("_continuation", []))]:
        if name and name != m["name"] and name in others - mine_old:
            return trouble(f"pane has {name}'s session")
    answer = timed or key.startswith(("answer ", side_wait.PREFIX))
    if flow.never_type(db, who, again["state"], allow_shell=allow_shell, what=what, answer=answer, stop_key=stop_key,
                       target=wake_target(key, n["task"])):
        return []
    if key.startswith(side_wait.PREFIX) and not side_wait.matches(db, cfg, again, n, now, flow.pick):
        return []
    if key.startswith(idle_rotation.RESUME) and not idle_rotation.resume_matches(db, cfg, n, flow.pick):
        return []
    info = None
    if what == Action.CLEAR:
        info = (flow.rotation_source(db, who, again, now) if key.startswith(idle_rotation.CLEAR)
                else flow.clear.source(db, who, again, now, key.startswith("clear-direct ")))
        if not info:
            return []
    if what == Action.COMPACT and not key.startswith(WAIT_COMPACT) and not (again["used"] >= pane.worth and 0 < again.get("cache_ends", 0) - now <= pane.cache_ends):
        return []
    if what in (Action.NEXT, Action.STOP, Action.LATER_CMD) and n["task"] and not stop_key:
        t = loop_tasks.dispatch_target(db, n["task"])
        if (what in (Action.STOP, Action.LATER_CMD) or n["key"].startswith(("remind ", "until "))) and (not t or t["state"] != "RUNNING" or t["member"] != who):
            return []
        if what == Action.NEXT and n["key"].startswith("next ") and (not t or t["state"] != "READY" or running(db, who)):
            return []
        if what == Action.NEXT and n["key"].startswith("side "):
            if not t or t["state"] != "READY" or not t["side"] or side_running(db, who) or side_wait.main_wait(db, who)[1]:
                return []
    return _type(db, cfg, s, again, n, now, flow, pane, trouble, info)


def _type(db, cfg, s, again, n, now, flow, pane, trouble, info):
    who, what = n["member"], n["types"]
    end = request_deadline(cfg, who, again, what, n["key"])
    if end is not None and time.time() >= end:
        return []
    if pane.prepare:
        return pane.prepare(Typing(cfg, s, again, n, now, info, trouble))
    if n["key"].startswith((idle_rotation.SAVE, idle_rotation.CLEAR)):
        return _type_rotation(db, cfg, {**s, **again}, n, flow, pane, info, trouble)
    recorded = False

    def record():
        nonlocal recorded
        record_type(db, Typing(cfg, s, again, n, now, info, trouble), flow)
        recorded = True

    try:
        why = _deliver(db, cfg, pane, n, flow.line(what, who), again, record)
    except RotationCancelled:
        return []
    if why == UNCERTAIN:
        return trouble(why)
    if why:
        return trouble(f"can't type: {why}") if now - n["at"] >= flow.tell else []
    if not recorded:
        record()
    flow.log_delivery(n)
    return []


class RotationCancelled(Exception):
    pass


def record_type(db, job, flow):
    n = job.notice
    who, what = n["member"], n["types"]
    state = {**job.state, **job.fresh}
    if not idle_rotation.permits(db, job.cfg, who, state, time.time(), what, n["key"]):
        raise RotationCancelled
    timer = flow.clear.timer(job.state, job.now) if what == Action.CLEAR else None
    flow.record(db, n, job.info, timer)


def claim_rotation(db, cfg, state, notice, info, flow):
    who, what, key = notice["member"], notice["types"], notice["key"]
    now = time.time()
    if not idle_rotation.permits(db, cfg, who, state, now, what, key):
        raise RotationCancelled
    if what == Action.CLEAR and info != flow.rotation_source(db, who, state, now):
        raise RotationCancelled
    attempt = idle_rotation.claim(db, cfg, who, state, now, key, info)
    if not attempt:
        raise RotationCancelled
    loop_notices.commit_delivery(db)
    return attempt


def _deliver(db, cfg, pane, n, line, seen, record):
    return deliver_checked(cfg, pane, n, line, seen, record, lambda: value(db, SERVER_PIN),
                           lambda: loop_notices.claim_transcript_toggle(db, n["id"]))


def deliver_checked(cfg, pane, n, line, seen, record, pin, toggle, *, lifecycle=None):
    target = cfg["members"][n["member"]]["pane"]
    recheck = pane.restore(cfg, target, seen, pin, toggle) if isinstance(line, FixedLine) else None
    if recheck is False:
        return "no input line is to be seen"

    def claim():
        if not recheck():
            raise Changed
        record()

    before_enter = claim if recheck else record
    try:
        if n["types"] == Action.RENAME:
            return (lifecycle or embedded_runtime.lifecycle()).rename_session(pane, cfg, n["member"], seen, before_enter)
        return pane.type_line(cfg, target, line, before_enter=before_enter, seen=seen)
    except Changed:
        return CHANGED


def _type_rotation(db, cfg, s, n, flow, pane, info, trouble):
    who, what, key = n["member"], n["types"], n["key"]
    attempt = None

    def claim():
        nonlocal attempt
        attempt = claim_rotation(db, cfg, s, n, info, flow)

    try:
        why = _deliver(db, cfg, pane, n, flow.line(what, who), s, claim)
    except RotationCancelled:
        return []
    if why == UNCERTAIN:
        return trouble(why)
    if attempt and not why and what == Action.SAVE:
        n["typed"] = attempt["at"]
        loop_notices.mark_typed(db, n["id"], n["typed"])
        flow.log_delivery(n)
    return []
