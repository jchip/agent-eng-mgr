"""Reapply settings to one verified idle member selected by the lead's command."""
from dataclasses import dataclass
import os
import subprocess
import time
from types import ModuleType
from typing import Callable

from agents.member_lifecycle import local
from domain.assistants import member as assistant
from domain.errors import No
from domain.team import lead_only
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices
from store.db import DatabaseError
from store.state import SERVER_PIN, read
from . import embedded_runtime, idle_rotation, lead_cache, member_context, session_activity, start_adoption
from .integration import PENDING


@dataclass(frozen=True)
class RestartIO:
    launch: ModuleType
    window: ModuleType
    look: Callable
    read_timer: Callable
    alone: Callable
    work: Callable
    forget: Callable


def _target(io, db, cfg, pin, who):
    m, meta = cfg["members"].get(who, {}), cfg["meta"]
    if not local(cfg, who):
        raise No(f"restart is unavailable for {who}: expected a local member")
    pane = m.get("pane")
    if (not pane or m.get("out") or who in meta["lead"] or pane == meta.get("loop_pane")
            or pane in meta.get("lead_panes", {}).values() or not pin or pin != io.window.server(cfg)):
        raise No("no pinned member pane")
    if wrong := io.work(db, cfg, who, True):
        raise No(wrong[0])
    launch = io.launch.records()
    if launch.get("session", [])[:2] != pin:
        raise No("cannot verify ownership")
    return pane, launch


def recover(io, configured, lead, who, apply):
    """A lead can launch one absent member. There is no stop or pane creation here."""
    source = configured()
    try:
        with io.alone(), source.data() as db:
            cfg, pin = source.team(), read(db, SERVER_PIN)
            lead_only(cfg, lead, "recover a member")
            if os.environ.get("ENG_MEMBER"):
                raise No("a member cannot recover a member")
            lead_cache.require_free(db)
            pane, launch = _target(io, db, cfg, pin, who)
            record = launch["panes"].get(who, {})
            if who in launch.get("relaunch", {}):
                raise No("retry the pending aem team integrate --apply instead")
            if (not record.get("prompt") or not record.get("birth") or not record.get("image")
                    or io.launch.process_started(record["pid"]) == record["birth"]):
                raise No("no verified exited assistant in this pane")
            _check_return(io, source, db, cfg, who, pane)
            row = start_adoption.returned_shell(io.launch, cfg, launch, who, pane)
            if not row or source.team() != cfg or io.window.server(cfg) != pin or io.launch.records() != launch:
                raise No("cannot verify the original member shell")
            _, line = io.launch._program(cfg, who, io.launch.command(cfg, who))
            embedded_runtime.lifecycle().resume(io.launch, cfg, who, launch, row, line, record["shell"], preview=not apply)
            if not apply:
                return f"PLAN: recover {who} in {pane}. Use --apply to launch"
            if not io.launch.owned(cfg, who, pane) or io.launch.records()["panes"][who] == record:
                raise No("cannot verify recovered member")
            io.forget(db, who)
            return f"recovered {who} in {pane}"
    except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError, AttributeError):
        raise No("cannot verify member recovery") from None


def restart(io, configured, who):
    """Hold both locks through replacement. The launcher makes the final idle and ownership checks."""
    try:
        source = configured()
        with io.alone(), source.data() as db:
            lead_cache.require_free(db)
            cfg, pin = source.team(), read(db, SERVER_PIN)
            pane, launch = _target(io, db, cfg, pin, who)
            m = cfg["members"][who]
            record = launch["panes"][who]
            if who in launch.get("relaunch", {}):
                if (read(db, PENDING) or {}).get(who) != record:
                    raise No("no pending integration restart")
                _check_return(io, source, db, cfg, who, pane)
                if source.team() != cfg or io.window.server(cfg) != pin or io.launch.records() != launch:
                    raise No("member changed during recovery checks")
                result = embedded_runtime.lifecycle().resume_integration(io.launch, cfg, who, pane, launch)
            else:
                if not io.launch.verified(cfg, launch, who, pane, io.launch.panes(cfg)):
                    raise No("cannot verify ownership")
                seen = _observe(io, source, db, cfg, who, record)
                _require_unused(db, who, m, seen)
                if (_observe(io, source, db, cfg, who, record) != seen or source.team() != cfg
                        or io.window.server(cfg) != pin or io.launch.records() != launch
                        or not io.launch.verified(cfg, launch, who, pane, io.launch.panes(cfg))):
                    raise No("member changed during restart checks")
                result = embedded_runtime.lifecycle().restart(io.launch, cfg, who, pane, cfg, integration=True)
            if (result != pane or not io.launch.owned(cfg, who, pane)
                    or io.launch.records()["panes"][who] == record):
                raise No("cannot verify replacement")
            io.forget(db, who)
        return "restarted"
    except No as e:
        return f"deferred: {e}"
    except (OSError, subprocess.SubprocessError, DatabaseError, ValueError, LookupError, TypeError, AttributeError):
        return "deferred: cannot verify member or restart"


def _check_return(io, source, db, cfg, who, pane):
    # The stopped assistant no longer carries its identity. Refuse any conflicting claim.
    seat = io.window.seats(cfg)
    carried = io.window.carriers(seat)
    here = source.tops(seat)
    if (pane in carried or pane in here or any(who in ids for ids in carried.values())
            or any(s.get("name") == cfg["members"][who]["name"] for s in here.values())
            or any(i != who and m.get("pane") == pane for i, m in cfg["members"].items())):
        raise No("conflicting member identity")
    _require_clear(db, who, (read(db, "states") or {}).get(who, {}))


def _observe(io, source, db, cfg, who, record):
    placed, pane = source.placed(cfg, db), record["pane"]
    m = placed["members"][who]
    if who in placed["numbered"] or m.get("pane") != pane:
        raise No("cannot confirm member identity")
    s = dict(io.look(m, io.window.seats(cfg)) or {})
    if not idle_rotation.screen_idle(s) or io.read_timer(cfg, m, s, time.time()) != (None, None):
        raise No("member is not idle or has a timer")
    tool = assistant(m)
    if s.get("agent", tool.name) != tool.name:
        raise No("assistant changed")
    if tool.external:
        s["agent"] = tool.name
    elif (s.get("_continuation") or (s.get("_model_identity") or [])[:2] != [record["pid"], record["birth"]]
          or io.window.input_line(cfg, pane) != ""):
        raise No("cannot verify session and empty input")
    return s


def _require_clear(db, who, old):
    item = idle_rotation.entry(db, who)
    clear = (read(db, "clear_contexts") or {}).get(who, {})
    if (item.get("phase") not in (None, "cleared") or clear.get("typed", 0) > clear.get("confirmed", 0)
            or member_context.checkpoint_wanted(db, who, old) or idle_rotation.waiting_on_log(db, who)
            or any(who in (read(db, k) or {}) for k in ("ready_assignments", "timed_wakes"))):
        raise No("pending work or reset")
    return item


def _require_unused(db, who, m, s):
    old = (read(db, "states") or {}).get(who, s)
    item = _require_clear(db, who, old)
    identity = (s.get("_model_identity") or [])[:4]
    agent = assistant(m).name
    if (old.get("agent", agent) != agent or old.get("_rotation_process", identity) != identity
            or old.get("session") != s.get("session") or not idle_rotation.screen_idle(old)
            or any(state.get("user_prompt") or state.get("timer_end") or state.get("last_timer_end") for state in (old, s))):
        raise No("member has activity or changed sessions")
    history = session_activity.fresh(db, who, s)
    if history is False or history is None and item.get("phase") != "cleared":
        raise No("cannot verify unused session")
    if item.get("phase") == "cleared":
        _require_current_clear(db, who, m, item, old, s)


def _require_current_clear(db, who, m, item, old, s):
    """A verified external clear may have no session ID or readable prompt history."""
    at = item.get("epoch", 0)
    if (not m.get("manage_context") or not item.get("key", "").startswith(idle_rotation.CLEAR + who + " ")
            or not 0 < at <= time.time() or item.get("at") != at or item.get("pane") != m["pane"]
            or item.get("session") and item["session"] != s.get("session")):
        raise No("cannot verify a current clear")
    saved = (read(db, "saved") or {}).get(who, {})
    if (saved.get("at", 0) > at or any(idle_rotation.activity(db, who, state, item) for state in (old, s))
            or loop_activity.latest_member_work(db, who) >= at
            or loop_notices.latest_typed(db, who, Action.NEXT, *idle_rotation.RESET_ACTIONS) > at):
        raise No("member has activity after the clear")
