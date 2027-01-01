"""Ask the lead twice whether the idle team has no work, then ask once to pause AEM. AEM never pauses itself.

Only an explicit reply to an open, shown question counts. Any sign of work starts again from zero.
The caller owns the transaction: observe() once per completed live round, confirm() for a reply, reset() for a new mode."""
from domain.errors import No
from domain.notice import notice
from domain.team import lead_only
from domain.values import ActionKind as Action
from store import chat_eligible, idle_work, loop_notices, notices
from store.state import REFRESH_CLAIM, read, value
from . import idle_rotation, lead_reset_state
from .job_watch import open_escalations
from .member_context import checkpoint_wanted

KEY = "idle_pause"      # {seq, count, open: id of the question, requested, at, marks}
OWN = "idle pause "     # the notice keys
STALE = 180             # a reply needs a round that is no older
NEEDED = 2


def _on_duty(cfg):
    return [who for who, m in cfg["members"].items() if not m.get("out")]


def _marks(db, cfg):
    """Changes when there was work or another team, also if it came and went between two rounds."""
    busy = read(db, "busy_after_idle") or {}
    members = {who: [m.get("name"), m.get("agent"), m.get("model"), bool(m.get("out")), busy.get(who)]
               for who, m in cfg["members"].items()}
    return dict(idle_work.marks(db), members=members, leads=list(cfg["meta"]["lead"]))


def _work(db, cfg, states):
    """Work that is open now. It ends the count."""
    if task := idle_work.open_task(db):
        return f"task {task['id']} is {task['state']}"
    if wait := next((w for w in (read(db, "untils") or {}).values() if not w.get("ended")), None):
        return f"{wait['member']} waits for a log"
    if item := idle_work.open_request(db):
        return f"{item['kind']} {item['id']} is {item['status']}"
    if open_escalations(db):
        return "a job needs a decision"
    for who in _on_duty(cfg):
        s = states.get(who) or {}
        if s.get("state") in ("busy", "shell", "waiting"):
            return f"{who} is {s['state']}"
        if s.get("timer_end"):
            return f"{who} has a timer"


def _pending(db, members, states):
    """A member with an action still to come. No task is open here, so an old line for a task is over, and so is one of an
    earlier idle time. What was typed is no longer here: a send in progress has its own claim."""
    busy = read(db, "busy_after_idle") or {}
    for n in idle_work.untyped(db):
        who = n["member"]
        if who not in members or busy.get(who, 0) > n["at"]:
            continue
        if (n["types"] in (Action.SAVE, Action.CLEAR) and states[who].get("since") is not None
                and idle_rotation.episode(who, states[who]) not in n["key"]):
            continue
        return who


def _unsure(db, cfg, states, now):
    """Why idleness is not certain now. It only holds the question and the reply."""
    members = _on_duty(cfg)
    if not members:
        return "no member is on duty"
    for who in members:
        s = states.get(who) or {}
        if not idle_rotation.screen_idle(s):
            return f"{who} is {s.get('state') or 'unknown'}" + (" with text or a dialog" if s.get("state") == "idle" else "")
        clear = (read(db, "clear_contexts") or {}).get(who, {})
        if (idle_rotation.entry(db, who).get("phase") not in (None, "cleared") or checkpoint_wanted(db, who, s)
                or clear.get("typed", 0) > clear.get("confirmed", 0)):
            return f"the context of {who} is being saved or cleared"
        if any(who in (read(db, key) or {}) for key in ("ready_assignments", "timed_wakes")):
            return f"{who} is about to get work"
    if read(db, REFRESH_CLAIM) or lead_reset_state.held_owners(db, now):
        return "a refresh or a lead clear is running"
    if read(db, "round_send_claims") or any((read(db, "chat_wakes") or {}).get(who, {}).get("status") == "sending" for who in members):
        return "a delivery is in progress"
    if who := _pending(db, members, states):
        return f"an action for {who} is not delivered yet"
    if idle_work.unread(db, OWN):
        return "there are unread notices. Read them first"
    if who := next((w for w in [*members, *cfg["meta"]["lead"]] if chat_eligible.token(db, w)), None):
        return f"{who} has unread chat messages"


def _again(db, state, now, marks=None):
    """Count from zero and withdraw what is still unread. The number goes on, so an old reply never fits."""
    for kind in ("question", "request"):
        notices.retire_key(db, f"{OWN}{kind} {state.get('seq', 0)}", now)
    value(db, KEY, dict(seq=state.get("seq", 0), count=0, open=None, requested=False, at=now, marks=marks))


def observe(db, cfg, states, now):
    """The lead notice of this round, or None."""
    if read(db, "mode") != "live":
        return None
    state, marks = read(db, KEY) or {}, _marks(db, cfg)
    if _work(db, cfg, states):
        if state.get("marks") or not state:
            _again(db, state, now)
        return None
    if state.get("marks") != marks:         # the first idle round. Only a later one asks
        _again(db, state, now, marks)
        return None
    if state["open"] or state["requested"] or now <= state["at"] or not idle_work.any_ended(db) or _unsure(db, cfg, states, now):
        return None
    lead = cfg["meta"]["lead"][0] if len(cfg["meta"]["lead"]) == 1 else "LEAD"
    if state["count"] >= NEEDED:
        value(db, KEY, dict(state, requested=True, at=now))
        return notice("NOW", f"{OWN}request {state['seq']}", None, None, "No work is left, confirmed twice. Check once more, then pause "
                      f"until further notice: aem mode off --from {lead}. To go on later: aem mode live --from {lead}", "lead")
    n = state["seq"] + 1
    value(db, KEY, dict(state, seq=n, open=n, at=now))
    return notice("NOW", f"{OWN}question {n}", None, None, f"Idle check {state['count'] + 1} of {NEEDED}: all members are idle. Check tickets, "
                  f"notices, tasks, waits and jobs. Only if there is no work: aem idle-confirm {n} --from {lead}. Otherwise handle the work", "lead")


def confirm(db, cfg, who, ident, now):
    """Count one reply to the open question, if the team is still idle."""
    lead_only(cfg, who, "confirm that there is no work")
    state = read(db, KEY) or {}
    if read(db, "mode") != "live":
        raise No("AEM is not live, so it asks nothing")
    if not ident or state.get("open") != ident:
        raise No(f"idle check {ident} is not open. It was answered, withdrawn or never asked")
    asked = loop_notices.by_key(db, f"{OWN}question {ident}")
    if not asked or asked["told"] is None:
        raise No(f"idle check {ident} was not shown yet. Read it first: aem notices")
    states = read(db, "states") or {}
    if why := _work(db, cfg, states):
        raise No(f"not counted: {why}")     # the next round starts again from zero
    late = not 0 <= now - (read(db, "beat") or 0) <= STALE
    if why := "the loop has no recent round" if late else _unsure(db, cfg, states, now):
        value(db, KEY, dict(state, open=None, at=now))      # else nobody would ask again
        loop_notices.commit_delivery(db)
        raise No(f"not counted: {why}. AEM asks again when that is over")
    if state["marks"] != _marks(db, cfg):
        raise No("not counted: there was work since the question. AEM starts again from zero")
    count = state["count"] + 1
    value(db, KEY, dict(state, count=count, open=None, at=now))
    return f"idle check {ident} confirmed, {count} of {NEEDED}. " + (
        "AEM asks you to pause after the next idle round" if count >= NEEDED else "AEM asks once more after another idle round")


def reset(db, now):
    """For a change of mode."""
    _again(db, read(db, KEY) or {}, now)
