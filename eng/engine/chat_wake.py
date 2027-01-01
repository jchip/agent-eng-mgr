"""Coalesced inbox wake delivery for idle members and leads through existing adapter transports."""
from dataclasses import dataclass
import os
from typing import Callable

from domain.assistants import member as assistant
from domain.usage import counted
from domain.values import ActionKind, FixedLine
from store import chat_eligible
from store.state import SERVER_PIN, value
from . import idle_rotation, lead_reset_state, remote_members


STATE = "chat_wakes"
_BACKOFF_BASE = 30
_BACKOFF_MAX = 300


def eligible_token(chat_run, db, cfg, who):
    """Return a coalesced digest of eligible unread DMs, invites, and @mentions, or None."""
    return chat_eligible.token(db, who)


def _pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def recover_in_db(db, alive=_pid_alive):
    """Convert any dead sender's in-flight inbox wake claim to uncertain."""
    wakes = dict(value(db, STATE) or {})
    changed = False
    for who, entry in wakes.items():
        if entry.get("status") == "sending" and not alive(entry.get("pid")):
            wakes[who] = {**entry, "status": "uncertain"}
            changed = True
    if changed:
        value(db, STATE, wakes)


def _idle_ok_to_wake(s):
    return (bool(s) and s.get("state") == "idle" and not s.get("draft") and not s.get("dialog")
            and (s.get("quota") is None or s["quota"] >= 1))


def _session_key(s):
    return (s.get("session"), tuple(s["pin"]) if isinstance(s.get("pin"), list) else s.get("pin"))


def _member_ready(db, cfg, who, s, now):
    m = cfg["members"].get(who, {})
    remote = remote_members.owner(cfg.get("remotes", {}), who)
    if remote and "inbox" not in cfg["remotes"][remote]["members"][who]:
        return False
    if m.get("out") or not (remote or m.get("pane")) or not _idle_ok_to_wake(s):
        return False
    return idle_rotation.permits(db, cfg, who, s, now, ActionKind.INBOX, "inbox ")


@dataclass(frozen=True)
class ChatWakeIO:
    data: Callable
    team: Callable
    folder: Callable
    program: Callable
    server: Callable
    seats: Callable
    chat_run: Callable
    observe_member: Callable
    observe_lead: Callable
    deliver_member: Callable
    deliver_lead: Callable
    remote_team: Callable = None


def _due(db, now, wakes, who, is_lead):
    """The recipient's token when it may be claimed now, or None."""
    token = chat_eligible.token(db, who)
    entry = wakes.get(who, {})
    if not token:
        if entry.get("status") in ("sent", "backoff"):
            wakes.pop(who)
        return None
    if entry.get("token") == token:
        status = entry.get("status")
        if status in ("sent", "uncertain", "sending") or (status == "backoff" and now < entry.get("until", 0)):
            return None
    if is_lead and (value(db, "lead_send_active") or value(db, "lead_notice_uncertain")
                    or lead_reset_state.blocks_wakes(db, who, now)):
        return None
    return token


def _claim_recipient(io, db, cfg, now, wakes, who, is_lead, seen):
    token = _due(db, now, wakes, who, is_lead)
    if not token or not (_idle_ok_to_wake(seen) if is_lead else _member_ready(db, cfg, who, seen, now)):
        return None
    pane = cfg["meta"]["lead_panes"][who] if is_lead else cfg["members"][who].get("pane")
    line = FixedLine(ActionKind.INBOX, who, program=io.program(), folder=io.folder()) if pane else None
    entry = wakes.get(who, {})
    tries = entry.get("tries", 0) if entry.get("token") == token else 0
    wakes[who] = {"token": token, "status": "sending", "at": now, "tries": tries,
                  "pid": os.getpid(), "session": _session_key(seen), "pane": pane}
    return (who, is_lead, pane, seen, line, token)


def _record_outcome(io, who, token, outcome, now):
    with io.data() as db:
        wakes = dict(value(db, STATE) or {})
        entry = wakes.get(who, {})
        if entry.get("token") != token or entry.get("status") != "sending":
            return False
        if outcome == "sent":
            wakes[who] = {"token": token, "status": "sent", "at": now, "tries": 0}
        elif outcome == "blocked":
            tries = entry.get("tries", 0) + 1
            delay = min(_BACKOFF_MAX, _BACKOFF_BASE * (2 ** (tries - 1)))
            wakes[who] = {"token": token, "status": "backoff", "at": now, "tries": tries, "until": now + delay}
        else:
            wakes[who] = {"token": token, "status": "uncertain", "at": now, "tries": entry.get("tries", 0)}
        value(db, STATE, wakes)
        return outcome == "sent"


def step(io, cfg, seat, now, *, busy_members=()):
    """Deliver at most one coalesced FixedLine(ActionKind.INBOX) per eligible idle recipient."""
    with io.data() as db:
        if value(db, "mode") != "live" or not chat_eligible.has_tables(db):
            return []
        pin = value(db, SERVER_PIN)
        if not pin and not cfg.get("remotes"):
            return []
        recover_in_db(db)
        wakes = dict(value(db, STATE) or {})
        leads, panes = set(cfg["meta"].get("lead", ())), cfg["meta"].get("lead_panes", {})
        recipients = [(w, False) for w in sorted(cfg["members"]) if w not in leads]
        recipients.extend((w, True) for w in sorted(leads) if panes.get(w))
        due = [(w, is_lead) for w, is_lead in recipients if w not in busy_members and _due(db, now, wakes, w, is_lead)]
        value(db, STATE, wakes)

    # Terminal reads are slow and must not hold the write lock. The claim checks everything again.
    if due and (not pin or io.server(cfg) != pin):
        due = [(w, lead) for w, lead in due if not lead and remote_members.owner(cfg.get("remotes", {}), w)]
    if not due:
        return []
    looks = {w: io.observe_lead(cfg, w, panes[w], seat, pin) for w, is_lead in due if is_lead}
    with io.data() as db:
        if value(db, "mode") != "live" or value(db, SERVER_PIN) != pin:
            return []
        wakes, states = dict(value(db, STATE) or {}), value(db, "states") or {}
        claims = [c for w, is_lead in due
                  if (c := _claim_recipient(io, db, cfg, now, wakes, w, is_lead, (looks if is_lead else states).get(w)))]
        value(db, STATE, wakes)

    delivered = []
    for who, is_lead, pane, seen, line, token in claims:
        try:
            outcome = _deliver_claim(io, cfg, seat, pin, who, is_lead, pane, seen, line, token, now)
        except Exception:
            outcome = "uncertain"
        if _record_outcome(io, who, token, outcome, now):
            delivered.append(who)
            if is_lead:
                with io.data() as db:
                    value(db, "lead_wakes", counted(value(db, "lead_wakes"), now, who, "chat"))
    return delivered


def _deliver_claim(io, cfg, seat, pin, who, is_lead, pane, seen, line, token, now):
    member = None if is_lead else cfg["members"][who]
    if not pane and member:
        ok, detail = remote_members.deliver(io.data, io.remote_team or io.team, cfg["remotes"], who, "inbox", seen.get("session"), token, epoch=seen.get("epoch"))
        return "sent" if ok else "uncertain" if detail.startswith("uncertain") else "blocked"

    def still_ready():
        # Look first, without the write lock. What changed during the look shows in the reads after it.
        if is_lead:
            fresh = io.observe_lead(cfg, who, pane, seat, pin)
        else:
            fresh = io.observe_member(member, seat if assistant(member).external else io.seats(cfg))
        if not _idle_ok_to_wake(fresh) or _session_key(fresh) != _session_key(seen):
            return False
        current = io.team()
        if current["meta"] != cfg["meta"] or current["members"].get(who) != cfg["members"].get(who) or io.server(current) != pin:
            return False
        with io.data() as db:
            entry = (value(db, STATE) or {}).get(who, {})
            if (value(db, "mode") != "live" or value(db, SERVER_PIN) != pin or chat_eligible.token(db, who) != token
                    or entry.get("token") != token or entry.get("status") != "sending"):
                return False
            if is_lead:
                return not (value(db, "lead_send_active") or value(db, "lead_notice_uncertain")
                            or lead_reset_state.blocks_wakes(db, who, now))
            return _member_ready(db, current, who, fresh, now)

    try:
        if not still_ready():
            return "blocked"
    except Exception:
        return "blocked"        # no delivery has started, so a retry is safe
    if is_lead:
        return io.deliver_lead(cfg, who, seen, line, still_ready)
    return io.deliver_member(cfg, member, pane, seen, line, still_ready)
