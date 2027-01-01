"""Guards for member commands and timed reservations."""
import subprocess

from agents import terminal_observe
from agents.adapters import adapter
from agents.member_probe import external
from domain.assistants import member as assistant
from domain.errors import No
from domain.idle_cache import WAIT_COMPACT as WAIT_COMPACT
from domain.terminal import endpoint
from domain.values import ActionKind as Action
from store import loop_activity, loop_tasks
from store.db import DatabaseError, get
from store.queue import running
from store.state import SERVER_PIN, value


def wake_target(key, task):
    """The task that a log or answer wake is for. Other wakes have no target."""
    return task if key.startswith(("answer ", "until ")) else None


def target_paused(db, n, never_type):
    """True when the task of a prepared wake no longer runs, or a stop came in between."""
    who, target = n["member"], wake_target(n["key"], n["task"])
    return target is not None and bool(not loop_activity.runs_with(db, target, who)
                                       or never_type(db, who, "idle", what=n["types"], answer=True, target=target))


def never_type(db, who, state, allow_shell, what, answer, stop_key, team, pending_stop, target=None):
    """Why nothing may be typed to this member now, or None. A task in WAITS from its own QUESTION, with no hold,
    does not keep the next line from a member: aem next then gives a second task. Not with a send command: that
    may clear the context first. An answer line never clears. /compact never starts or continues work.
    With a target that runs with this member, its other paused tasks don't block. An unconfirmed stop still does."""
    member = team()["members"].get(who, {}) if what else {}
    if member.get("manage_context") and what in (Action.SAVE, Action.CLEAR, Action.COMPACT):
        if state != "idle" or member.get("out") or pending_stop(db, who)[0] or loop_tasks.member_stopped(db, who):
            return "the member is unavailable for context maintenance"
        return None
    if what == Action.COMPACT.value:
        return None
    typed_next = what == Action.NEXT.value and (answer or not member.get("send"))
    if state == "shell" and not allow_shell:
        return "a command of its own still runs"
    if what == Action.STOP.value and stop_key:
        if state != "idle" or pending_stop(db, who)[1] != stop_key:
            return "no matching idle stop request"
        return None
    if target is not None and loop_activity.runs_with(db, target, who):
        waits = pending_stop(db, who)[0]
    else:
        waits = loop_tasks.waiting_for_member(db, who, skip_questions=typed_next)
    if waits:
        return f"task {waits['id']} is stopped" if waits["hold"] else f"task {waits['id']} waits for the lead's answer"
    mine = running(db, who)
    if mine:
        started = loop_activity.latest_start(db, mine["id"])
        done_rep = loop_activity.completed_report(db, mine["id"], who, started)
        if done_rep:
            return f"task {mine['id']} already has a {done_rep} report"
    return None


def can_type_ctx(m):
    """True when AEM can send /clear and save to this member (Claude Code, or external member with answer_send)."""
    if "remote" in m:
        return False
    if m.get("manage_context") and (assistant(m).external or m.get("state") or m.get("send")):
        return bool(m.get("send") and m.get("answer_send"))
    return not assistant(m).external and (not m.get("state") or bool(m.get("send") and m.get("answer_send")))


def can_wake(m):
    """True when AEM has a way to type a timed wake to this member: answer_send, or the pane of a native member."""
    return bool(m.get("answer_send") or not (external(m) or m.get("send")))


def uses_send(m, what):
    """True when AEM delivers this action through the member's send/answer_send/restart command rather than act()."""
    if "remote" in m:
        return what == Action.NEXT
    if assistant(m).external and what not in (Action.NEXT.value, Action.STOP.value) and not m.get("manage_context"):
        return False
    if what == Action.RESTART.value:
        return bool(m.get("restart"))
    if what == Action.COMPACT.value and not m.get("manage_context"):
        return False
    return bool(m.get("send") and (what == Action.NEXT.value or (m.get("answer_send") and what in (Action.SAVE.value, Action.CLEAR.value, Action.COMPACT.value, Action.STOP.value, Action.LATER_CMD.value, Action.END_WAIT.value))))


def external_send_allowed(db, cfg, who, member, state):
    """External commands need an idle member with a configured pane and any required server pin."""
    if "remote" in member:
        return state["state"] == "idle"         # its connector checks the terminal
    policy = assistant(member)
    if not policy.external:
        return True
    placed = who in cfg.get("env", ()) or (policy.numbered and who in cfg.get("numbered", ()))
    return bool(placed and member.get("pane") and state["state"] == "idle"
                and (not policy.numbered or value(db, SERVER_PIN)))


def agy_ready(who, cfg, member, idle, data, team, server, terminal, placed, look):
    """Recheck the pin, current placement and foreground before delivery."""
    try:
        with data() as db:
            saved = value(db, SERVER_PIN)
        if not saved or server(cfg) != saved:
            return False
        current = placed(team())
        if (endpoint(current) != endpoint(cfg) or current["members"].get(who) != member
                or who not in (*current.get("env", ()), *current.get("numbered", ())) or not member.get("pane")):
            return False
        if idle:
            seen = look(member, None)
            if seen["state"] != "idle" or not member.get("state"):
                return seen["state"] == "idle"
            # Recheck the pane independently, applying the same adapter rules to the fresh capture.
            name = assistant(member).name
            observed = look({"agent": name, "pane": member["pane"]}, None)
            merge = adapter(name).merge_state
            return (merge(seen, observed) if merge else observed)["state"] == "idle"
        return terminal_observe.in_foreground(terminal, cfg, member["pane"], assistant(member).foreground)
    except (No, DatabaseError, OSError, subprocess.SubprocessError):
        return False


def _blocked_except_time(db, cfg, t, no_machine):
    """True when READY task t is blocked by anything other than not_before."""
    looks_at = loop_tasks.looks_at(db, t["id"])
    for n in loop_tasks.needs(db, t["id"]):
        if get(db, n)["state"] != "DONE":
            return True
        if n not in looks_at and loop_tasks.has_open_review(db, n):
            return True
    if no_machine(db, cfg, t["id"], loop_tasks.machines(db, t["id"])):
        return True
    most = cfg.get("limits", {}).get("running_at_most", {}).get(str(t["priority"]))
    if most is not None:
        running = loop_tasks.running_at_priority(db, t["priority"])
        if running >= most:
            return True
    return False


def _can_reserve(db, cfg, states, t, w, misfit, never_type):
    """True when member w is eligible to be reserved for timed task t."""
    m = cfg["members"].get(w)
    if not m or m.get("out"):
        return False
    s = states.get(w)
    if s:
        if s.get("state") not in ("idle", "shell", "busy"):
            return False
        if s.get("quota") is not None and s["quota"] < 1:
            return False
    if misfit(db, cfg, t, w) is not None:
        return False
    if never_type(db, w, s["state"] if s else "idle", allow_shell=True, what=Action.STOP.value) is not None:
        return False
    return True
