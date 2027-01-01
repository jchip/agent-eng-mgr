"""Coalesced inbox wake delivery for idle members and leads through existing adapter transports."""
from dataclasses import dataclass
import json
import os
import uuid
from typing import Callable

from domain.assistants import member as assistant
from domain.usage import counted
from domain.values import ActionKind, FixedLine
from store import chat_eligible
from store.state import REFRESH_CLAIM, SERVER_PIN, value
from . import embedded_runtime, idle_rotation, lead_reset_state, member_inbox, remote_members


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


def _runs_in_background(m, s):
    """An empty prompt of Claude Code above its own background command. Other senders know no such state."""
    return (s or {}).get("state") == "shell" and not (assistant(m).external or m.get("state") or m.get("send"))


def _permitted_in_background(db, m, who, s):
    """A due rotation can't start beside a background command, so only one that has begun holds the wake."""
    return not ((value(db, REFRESH_CLAIM) or {}).get("who") == who or m.get("manage_context") and s.get("timer_end")
                or idle_rotation.entry(db, who).get("phase") in ("saving", "clearing", "blocked"))


def _session_key(s):
    return (s.get("session"), tuple(s["pin"]) if isinstance(s.get("pin"), list) else s.get("pin"))


def _member_ready(db, cfg, who, s, now):
    m = cfg["members"].get(who, {})
    remote = remote_members.owner(cfg.get("remotes", {}), who)
    if remote and "inbox" not in cfg["remotes"][remote]["members"][who]:
        return False
    if m.get("out") or not (remote or m.get("pane")):
        return False
    if not remote and _runs_in_background(m, s):
        return _idle_ok_to_wake(dict(s, state="idle")) and _permitted_in_background(db, m, who, s)
    if not _idle_ok_to_wake(s):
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
    probe_server: Callable = None
    generation: str = None
    owner: Callable = lambda decide: decide()


def _due(db, now, wakes, who, is_lead):
    """The recipient's token when it may be claimed now, or None."""
    token = chat_eligible.token(db, who) if is_lead else member_inbox.token(db, who, now)
    entry = wakes.get(who, {})
    if not token:
        if entry.get("status") in ("sent", "backoff"):
            wakes.pop(who)
        return None
    if entry.get("token") == token:
        status = entry.get("status")
        if status in ("sent", "uncertain", "sending") or (status == "backoff" and now < entry.get("until", 0)):
            return None
    if not is_lead:
        covered = {tuple(item) for item in member_inbox.covered(entry, token)}
        if all(tuple(item) in covered for item in token):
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
    retry = entry.get("token") == token and entry.get("phase") == "queued"
    if retry and (is_lead or not pane or entry.get("pane") != pane or entry.get("server") != value(db, SERVER_PIN)
                  or entry["session"] != json.loads(json.dumps(_session_key(seen)))):
        return None  # A recovered claim cannot follow a replacement session.
    tries = entry.get("tries", 0) if entry.get("token") == token else 0
    wakes[who] = {"token": token, "status": "sending", "at": now, "tries": tries,
                  "pid": os.getpid(), "session": _session_key(seen), "pane": pane}
    if not is_lead and (covered := member_inbox.covered(entry, token)):
        wakes[who]["covered"] = covered
    action_id = None
    if io.generation and pane and not is_lead:
        action_id = entry["id"] if retry else uuid.uuid4().hex
        wakes[who].update(id=action_id, generation=io.generation, phase="queued", server=value(db, SERVER_PIN))
    return (who, is_lead, pane, seen, line, token, action_id)


def _record_outcome(io, who, token, outcome, now, action_id):
    with io.data() as db:
        wakes = dict(value(db, STATE) or {})
        entry = wakes.get(who, {})
        if entry.get("token") != token or entry.get("status") != "sending":
            return False
        if action_id and (entry.get("id") != action_id or not embedded_runtime.owns(db, io.generation)):
            return False
        if outcome == "sent":
            wakes[who] = {"token": token, "status": "sent", "at": now, "tries": 0}
        elif outcome == "blocked":
            tries = entry.get("tries", 0) + 1
            delay = min(_BACKOFF_MAX, _BACKOFF_BASE * (2 ** (tries - 1)))
            wakes[who] = {"token": token, "status": "backoff", "at": now, "tries": tries, "until": now + delay}
            if entry.get("covered"):
                wakes[who]["covered"] = entry["covered"]
        else:
            wakes[who] = {"token": token, "status": "uncertain", "at": now, "tries": entry.get("tries", 0)}
        if action_id:
            wakes[who].update(id=action_id, generation=io.generation)
        value(db, STATE, wakes)
        return outcome == "sent"


def recipients(io, cfg, now, busy_members, *, leads=True):
    with io.data() as db:
        if value(db, "mode") != "live":
            return None, []
        pin = value(db, SERVER_PIN)
        if not pin and not cfg.get("remotes"):
            return None, []
        recover_in_db(db)
        wakes = dict(value(db, STATE) or {})
        lead_names, panes = set(cfg["meta"].get("lead", ())), cfg["meta"].get("lead_panes", {})
        people = [(w, False) for w in sorted(cfg["members"]) if w not in lead_names]
        if leads:
            people.extend((w, True) for w in sorted(lead_names) if panes.get(w))
        due = [(w, is_lead) for w, is_lead in people if w not in busy_members and _due(db, now, wakes, w, is_lead)]
        value(db, STATE, wakes)
        return pin, due


def claims(io, cfg, now, pin, due, looks):
    with io.data() as db:
        if value(db, "mode") != "live" or value(db, SERVER_PIN) != pin:
            return []
        if io.generation and not embedded_runtime.owns(db, io.generation):
            return []
        wakes, states = dict(value(db, STATE) or {}), value(db, "states") or {}
        claimed = [c for w, is_lead in due
                   if (c := _claim_recipient(io, db, cfg, now, wakes, w, is_lead, (looks if is_lead else states).get(w)))]
        value(db, STATE, wakes)
        return claimed


def attempt(io, cfg, seat, pin, claim, now):
    who, is_lead, pane, seen, line, token, action_id = claim
    try:
        outcome = _deliver_claim(io, cfg, seat, pin, who, is_lead, pane, seen, line, token, now, action_id)
    except Exception:
        outcome = "uncertain"

    def record():
        if not _record_outcome(io, who, token, outcome, now, action_id):
            return False
        if is_lead:
            with io.data() as db:
                value(db, "lead_wakes", counted(value(db, "lead_wakes"), now, who, "chat"))
        return True

    return io.owner(record)


def step(io, cfg, seat, now, *, busy_members=()):
    """Deliver at most one coalesced FixedLine(ActionKind.INBOX) per eligible idle recipient."""
    pin, due = recipients(io, cfg, now, busy_members)
    if due and (not pin or (io.probe_server or io.server)(cfg) != pin):
        due = [(w, lead) for w, lead in due if not lead and remote_members.owner(cfg.get("remotes", {}), w)]
    if not due:
        return []
    panes = cfg["meta"].get("lead_panes", {})
    looks = {w: io.observe_lead(cfg, w, panes[w], seat, pin) for w, is_lead in due if is_lead}
    return [claim[0] for claim in claims(io, cfg, now, pin, due, looks) if attempt(io, cfg, seat, pin, claim, now)]


def _deliver_claim(io, cfg, seat, pin, who, is_lead, pane, seen, line, token, now, action_id):
    if not pane and not is_lead:
        ok, detail = remote_members.deliver(io.data, io.remote_team or io.team, cfg["remotes"], who, "inbox", seen.get("session"), token, epoch=seen.get("epoch"), owner=io.owner)
        return "sent" if ok else "uncertain" if detail.startswith("uncertain") else "blocked"

    member = None if is_lead else cfg["members"][who]

    def still_ready(arm=False):
        # Look first, without the write lock. What changed during the look shows in the reads after it.
        if is_lead:
            fresh = io.observe_lead(cfg, who, pane, seat, pin)
        else:
            fresh = io.observe_member(member, seat if assistant(member).external else io.seats(cfg))
        if is_lead and not _idle_ok_to_wake(fresh) or not fresh or _session_key(fresh) != _session_key(seen):
            return False
        current = io.team()
        if current["meta"] != cfg["meta"] or current["members"].get(who) != cfg["members"].get(who) or io.server(current) != pin:
            return False
        return io.owner(lambda: authorize(fresh, current, arm))

    def authorize(fresh, current, arm):
        with io.data() as db:
            wakes = value(db, STATE) or {}
            entry = wakes.get(who, {})
            latest = chat_eligible.token(db, who) if is_lead else member_inbox.token(db, who, now)
            if (value(db, "mode") != "live" or value(db, SERVER_PIN) != pin or latest != token
                    or entry.get("token") != token or entry.get("status") != "sending"
                    or io.generation and not embedded_runtime.owns(db, io.generation)):
                return False
            if is_lead:
                return not (value(db, "lead_send_active") or value(db, "lead_notice_uncertain")
                            or lead_reset_state.blocks_wakes(db, who, now))
            if not _member_ready(db, current, who, fresh, now):
                return False
            if action_id:
                if (entry.get("id") != action_id or entry.get("phase") != "queued"
                        or not embedded_runtime.owns(db, io.generation)):
                    return False
                if arm:
                    entry["phase"] = "armed"
                    value(db, STATE, wakes)
            return True

    return _deliver_local(io, cfg, claim_target=(who, is_lead, seen, line, action_id), still_ready=still_ready)


def _deliver_local(io, cfg, claim_target, still_ready):
    who, is_lead, seen, line, action_id = claim_target
    if action_id:
        return io.deliver_member(cfg, who, seen, line, still_ready, action_id)
    try:
        if not still_ready():
            return "blocked"
    except Exception:
        return "blocked"        # no delivery has started, so a retry is safe
    if is_lead:
        return io.deliver_lead(cfg, who, seen, line, still_ready)
    return io.deliver_member(cfg, who, seen, line, still_ready)
