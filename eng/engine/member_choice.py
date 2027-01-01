"""Member eligibility, rest periods and preference among available peers."""
import time

from domain.assistants import member as assistant
from domain.member import Member, rank_order
from domain.team import called
from store import assignment, queue, reports, tasks as task_store
from store.state import value
from . import assistant_refresh, ready_assignment, remote_members, task_activity


def not_for(names, /, db, cfg, t, who, *, ignore_only=False):
    """Why the task's own rules keep this member away, or None."""
    if remote_members.owner(cfg.get("remotes", {}), who) and remote_members.needs_files(db, t):
        return "this task needs files on the central team"
    member = Member.from_config(who, cfg["members"][who])
    only = () if ignore_only else names(db, t["id"], "only")
    return member.not_for(t["level"], only, names(db, t["id"], "never"), assignment.minimum(db, t["id"]))


def recent_beat(value, dead, db):
    beat = value(db, "beat")
    if beat and 0 <= time.time() - beat <= dead and value(db, "mode") != "off":
        return beat


def observed_busy(value, dead, /, db, who, seconds=0):
    """Only a recent loop observation can justify delaying or redirecting a return."""
    beat = recent_beat(value, dead, db)
    if not beat:
        return False
    state = (value(db, "states") or {}).get(who, {})
    since = state.get("since")
    return (state.get("state") == "busy" and since is not None
            and beat - max(since, value(db, "awake") or 0) >= seconds)


def transferable(picker, dead, held, db, t):
    return (t["state"] == "READY" and assignment.returning(db, t["id"], t["member"])
            and recent_beat(picker.value, dead, db) and not held(db, t["id"]))


def occupied(picker, dead, timeout, held, /, db, cfg, t):
    """Follow live handouts to independent work. A cycle alone cannot displace an owner."""
    seen = set()
    saved = None
    while True:
        owner = t["member"]
        if (queue.side_running if t["side"] else queue.running)(db, owner):
            return True
        if owner in seen or picker.value(db, "mode") != "live":
            return False
        seen.add(owner)
        if saved is None:
            saved = picker.value(db, ready_assignment.KEY) or {}
            states = picker.value(db, "states") or {}
            exhausted, _ = ready_assignment.quota_status(db, cfg, states, time.time())
        item = saved.get(owner)
        if not item or item["task"] == t["id"]:
            return False
        t = queue.ready_task(db, item["task"])
        if not ready_assignment.valid(picker, db, cfg, owner, item, t, states, time.time(),
                                      check_return=False, exhausted=exhausted):
            return False
        if t["member"] in (None, owner):
            return True
        if not transferable(picker, dead, held, db, t):
            return False
        if observed_busy(picker.value, dead, db, t["member"], timeout):
            return True


def open_return(picker, dead, timeout, held, /, db, cfg, t):
    return (transferable(picker, dead, held, db, t)
            and (occupied(picker, dead, timeout, held, db, cfg, t)
                 or observed_busy(picker.value, dead, db, t["member"], timeout)))


def misfit(open_return, member_free, value, not_for, /, db, cfg, t, who, *, ignore_only=False):
    """Why this member can't have it, or None."""
    if cfg["members"][who].get("out"):
        return f"you are out: {cfg['members'][who]['out']}"
    if queue.worked_on_source(db, t["id"], who):
        return "it looks at your own work"
    if queue.reviewed_task(db, t["id"], who):
        return "you looked at it"
    if t["member"] not in (None, who):
        if (open_return and not open_return(db, cfg, t)) or not member_free(
                db, cfg, who, t, value(db, "states") or {}, value(db, "reservations") or {}):
            return f"it belongs to {called(cfg, t['member'])}"
    return not_for(db, cfg, t, who, ignore_only=ignore_only)


def rest_until(value, /, db, cfg, who, now=None):
    """Timestamp until which member who rests after its last ended task, or None."""
    settings = cfg["members"].get(who)
    if settings and settings.get("rest_minutes"):
        ended = (value(db, "rest_from") or {}).get(who)
        return Member.from_config(who, settings).rest_until(ended, time.time() if now is None else now)


def record_rest(value, /, db, who, at=None):
    """Records when member who finished a non-side task (DONE, GO, RED, NOGO, handed back)."""
    rest = dict(value(db, "rest_from") or {})
    rest[who] = time.time() if at is None else at
    value(db, "rest_from", rest)


def answered_own_task(db, t, who):
    """True when READY task t belongs to who and its latest report is an ANSWER."""
    if t["member"] != who:
        return False
    last = reports.latest(db, t["id"])
    return bool(last and last["state"] == "ANSWER")


def rest_reason(rest_until, value, answered_own_task, hm, /, db, cfg, t, who, reservations=None, now=None):
    """Reason why resting member who cannot take READY task t now, or None."""
    if assistant_refresh.blocks_assignment(db, who):
        return "being refreshed"
    until = rest_until(db, cfg, who, now)
    if not until:
        return None
    if reservations is None:
        reservations = value(db, "reservations") or {}
    if reservations.get(str(t["id"]), {}).get("member") == who:
        return None
    if answered_own_task(db, t, who):
        return None
    return f"rests until {hm(until)}"


def member_free(rest_until, running, side_running, external, /, db, cfg, who, t, states, reservations):
    """True when member who can take READY task t right now (not running, not out, not resting, quota left, not held)."""
    m = cfg["members"].get(who)
    if not m or m.get("out") or assistant_refresh.blocks_assignment(db, who):
        return False
    bindings = cfg.get("remotes", {})
    if remote_members.owner(bindings, who):
        seen = remote_members.reading(remote_members.load(db), bindings, who)
        if remote_members.presence(seen, time.time()) != "online":
            return False
    if rest_until(db, cfg, who):
        return False
    if running(db, who) is not None:
        return False
    aside = side_running(db, who)
    if aside and (t["side"] or task_activity.resume_first(db, aside, t)):
        return False
    if not t["side"]:
        my_res = next((int(tid) for tid, r in reservations.items() if r.get("member") == who), None)
        if my_res is not None and my_res != t["id"]:
            return False
    typed_next = not m.get("send")
    if queue.blocked_by_wait(db, who, typed_next):
        return False
    if states is not None:
        s = states.get(who)
        if s is None:
            return False
        if s.get("state") != "idle" and not (s.get("state") == "shell" and not external(m)):
            return False
        if s.get("quota") is not None and s["quota"] < 1:
            return False
    return True


def preferred_free(misfit, member_free, /, db, cfg, t, states, reservations, who, *, rank_only=False, quota=None):
    """One-line reason why READY task t is left for a free preferred member instead of who, or None."""
    if reservations.get(str(t["id"]), {}).get("member") == who:
        return None
    level = t["level"]
    me = cfg["members"][who]
    score = rank_order(cfg, level, who)
    states_view = states or {}
    exhausted, warned = ((), ()) if rank_only else (quota if quota is not None else
                                                    ready_assignment.quota_status(db, cfg, states, time.time()))
    soft = warned and ready_assignment.transferable_new(db, t, reservations, value(db, "deferred") or {})

    def healthy_idle(n):
        s, m = states_view.get(n, {}), cfg["members"][n]
        return (n not in warned and s.get("state") == "idle" and ready_assignment.available(s)
                and (not assistant(m).external or m.get("send") or remote_members.owner(cfg.get("remotes", {}), n)))

    if soft and who in warned:
        alternatives = [n for n in cfg["members"] if n not in exhausted and healthy_idle(n)
                        and misfit(db, cfg, t, n) is None and member_free(db, cfg, n, t, states, reservations)]
        if alternatives:
            best = min(alternatives, key=lambda n: rank_order(cfg, level, n))
            return f"left for {called(cfg, best)} (Gemini weekly quota forecast)"
    peers = []
    for n, m in cfg["members"].items():
        other = rank_order(cfg, level, n)
        if n == who or n in exhausted or other > score or (soft and n in warned and healthy_idle(who)):
            continue
        if other == score and (rank_only or not (m.get("first") or level in m.get("takes_first", ()))):
            continue
        if misfit(db, cfg, t, n) is None and member_free(db, cfg, n, t, states, reservations):
            peers.append(n)
    if peers:
        best = min(peers, key=lambda n: rank_order(cfg, level, n))
        if rank_order(cfg, level, best) < score:
            return f"left for {called(cfg, best)} (seniority)"
    if rank_only:
        return None
    if level not in me.get("takes_first", ()):
        tf = [n for n in peers if level in cfg["members"][n].get("takes_first", ())]
        if tf:
            return f"left for {', '.join(called(cfg, n) for n in tf)} (takes {level} first)"
    if not me.get("first") and level not in me.get("takes_first", ()):
        ff = [n for n in peers if cfg["members"][n].get("first")]
        if ff:
            return f"left for {', '.join(called(cfg, n) for n in ff)} (first)"
    return None


def continues_work(last_task, /, db, t, who):
    """True when READY task t continues who's earlier work (comes back to its builder, or --continues its last task)."""
    if t["member"] == who:
        return True
    prev = t["continues"]
    if not prev:
        return False
    row = task_store.owner(db, prev)
    return bool(row and row["member"] == who and last_task(db, who) == prev)
