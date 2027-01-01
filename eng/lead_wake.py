"""Reaching the lead directly from the loop: types one fixed command into the lead's idle pane when notices wait."""
import os, time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from typing import Callable

from cli.codex_checkpoint import lead_reset as codex_reset
from domain.assistants import PROFILES
from domain.errors import No
from domain.team import lead_only
from engine import lead_items, lead_low_context, lead_policy, lead_cache, lead_refresh, lead_reset, team_observation
from engine.delivery_workers import inline, transaction
from engine.lead_delivery import DeliveryIO, LeadDelivery, WakeChecks
from engine import lead_reset_state
from store import notices as notice_store
from store.db import folder
from store.state import SERVER_PIN, read, value

import window
from agents.claude_probe import process_started, registration, sessions
from agents import claude_input, lead_input, member_probe, session_delivery

RETRY_FIRST = 300               # 5 min after first try if still unread
RETRY_AGAIN = 600               # 10 min between later tries
ALARM_TRIES = 3                 # after 3 unread tries, dashboard shows red
BLOCKED_ALARM = 600             # after 10 min unable to type, dashboard shows red with reason
WAIT_ALIVE = 60                 # max seconds since aem wait's last heartbeat before it counts as dead


@dataclass(frozen=True)
class LeadSource:
    data: Callable
    team: Callable
    program: Callable
    command: Callable
    probe: Callable
    log: Callable
    notice_age: Callable
    beat_age: Callable
    report_notices: Callable
    refresh_checkin: Callable
    refresh_launch: Callable = None


_source = None


def bind(source):
    global _source
    _source = source


def _configured():
    if _source is None:
        raise No("lead notice delivery needs AEM startup")
    return _source


# For members and leads. Slash commands and sessions without a message channel are typed under guard.
_session_io = session_delivery.SessionIO(
    team=lambda: _configured().team(), server=lambda cfg: window.server(cfg), seats=lambda cfg: window.seats(cfg),
    registration=partial(registration, lambda seat: sessions(seat), started=lambda pid: process_started(pid)),
    started=lambda pid: process_started(pid),
    composer=lambda cfg, pane: window.input_line(cfg, pane), type_line=lambda *args, **kw: window.type_line(*args, **kw))
deliver_line = partial(session_delivery.deliver, _session_io)
restore_member_input = partial(claude_input.restore, _session_io, lambda cfg, *args: window.run(cfg, *args))


def _delivery_io():
    source = _configured()
    return DeliveryIO(data=source.data, team=source.team, folder=folder, program=source.program(),
                      server=window.server, seats=window.seats, probe=source.probe,
                      type_line=deliver_line, log=source.log)


def _observe(cfg, name, pane, seat, server):
    source = _configured()
    return team_observation.lead_agent(window.run, source.probe,
        lambda c, p: member_probe.agy_state(window.run, c, p, folder=folder),
        lambda c, p: member_probe.codex_state(window.run, c, p),
        process_started, cfg, name, pane, seat, server)


def request_compact(who):
    source = _configured()
    return lead_cache.request(source.data, source.team, _observe, window.server, window.seats, time.time(), who)


class LeadWake:
    """Delivers waiting lead notices by typing one fixed command into an idle lead pane."""

    pid_alive = staticmethod(lead_cache.pid_alive)

    @classmethod
    def waiter_alive(cls, db, now=None):
        """True only when the current aem wait has a fresh heartbeat and a living process."""
        now = time.time() if now is None else now
        heartbeat = read(db, "waiter_live")
        if not isinstance(heartbeat, dict) or not heartbeat.get("id") or heartbeat["id"] != read(db, "waiter"):
            return False
        return lead_policy.waiter_alive(heartbeat, now, WAIT_ALIVE, cls.pid_alive)

    @staticmethod
    def waiting_notices(db, now=None):
        """(count, oldest_at) of unread notices or due open decisions."""
        now = time.time() if now is None else now
        source = _configured()
        cfg = source.team()
        source.refresh_checkin(db, cfg, now)
        waiting = notice_store.waiting(db, read(db, "mode") != "live", now - source.notice_age(cfg),
                                       held=lead_reset_state.held_owners(db, now))
        return waiting if waiting[0] else lead_items.reminders(db, cfg, now)

    @staticmethod
    def due(state, now):
        """True when the next wake attempt is due (try 1 at once, but 90s after another wake; 5m after try 1, 10m after try 2+)."""
        return lead_policy.retry_due(state, now, RETRY_FIRST, RETRY_AGAIN)

    @classmethod
    def status(cls, db, now=None):
        """Snapshot of lead-wake state for aem status and the dashboard."""
        now = time.time() if now is None else now
        st = dict(read(db, "lead_wake") or {})
        count, oldest = cls.waiting_notices(db, now)
        tries = st.get("tries") or 0
        gone = bool(st.get("gone"))
        alive = cls.waiter_alive(db, now)
        blocked_since = st.get("blocked_since") or 0
        blocked_why = st.get("blocked_why") or ""
        blocked = bool(blocked_since and count and not alive and now - blocked_since >= BLOCKED_ALARM)
        return {
            "tries": tries,
            "last_at": st.get("last_at") or 0,
            "gone": gone,
            "pane": st.get("pane") or "",
            "count": count,
            "oldest": oldest,
            "unanswered": bool(tries >= ALARM_TRIES and count and not alive),
            "lead_gone": gone,
            "blocked": blocked,
            "blocked_since": blocked_since,
            "blocked_why": blocked_why,
            "cache_unavailable": read(db, "lead_cache_unavailable") or {},
            "low_context": lead_low_context.visible(db, _configured().team()),
            "resets": lead_reset_state.visible(db, _configured().team(), now),
        }

    @classmethod
    def read_notices(cls, who):
        """Return open decisions first, followed by unread events, without taking over aem wait."""
        source = _configured()
        cfg = source.team()
        lead_only(cfg, who, "read notices")
        now = time.time()
        with source.data() as db:
            lead_cache.expire_notices(db, now)
            beat = read(db, "beat") or 0
            mode = read(db, "mode")
            if not (beat and abs(now - beat) <= source.beat_age() and mode != "off"):
                source.report_notices(db, cfg, now)
            source.refresh_checkin(db, cfg, now, delivering=True)
            unread = notice_store.unread(db, mode != "live", held=lead_reset_state.held_owners(db, now))
            return lead_items.inbox(db, unread, now, source.command, who)

    @classmethod
    def mark_read(cls, notices):
        """Marks notices as told and resets wake retries once the lead reads them."""
        now = time.time()
        with _configured().data() as db:
            lead_items.record_reads(db, notices, now)
            lead_cache.mark_events(db, notices)
            notice_store.mark_read(db, (n.get("id") for n in notices), now)
            value(db, "lead_notice_uncertain", {})
            st = dict(read(db, "lead_wake") or {})
            if lead_policy.reset_attempts(st):
                value(db, "lead_wake", st)

    def _record_blocked(self, now, reason):
        with _configured().data() as db:
            cur = dict(read(db, "lead_wake") or {})
            if not cur.get("blocked_since"):
                cur["blocked_since"] = now
            cur["blocked_why"] = reason
            value(db, "lead_wake", cur)

    def _lead_order(self, cfg, lead_panes):
        leads = [n for n in cfg["meta"].get("lead", []) if n in lead_panes]
        leads += [n for n in lead_panes if n not in leads]
        return leads

    def step(self, cfg, seat, now, *, owner=inline):
        """Track lead availability and send the fixed notices command when due."""
        send = {} if owner is inline else {"owner": owner}
        if who := _cache_step(cfg, now, **send):
            return who
        checks = WakeChecks(lead_order=self._lead_order, waiter_alive=self.waiter_alive,
                            waiting_notices=self.waiting_notices, due=self.due, record_blocked=self._record_blocked)
        if who := _external_notice_step(cfg, checks, now, **send):
            return who
        return LeadDelivery(_delivery_io(), checks).step(cfg, seat, now, **send)


@contextmanager
def notice_session(who):
    """Serialize the CLI's read-and-mark operation with lead delivery."""
    source = _configured()
    lead_only(source.team(), who, "read notices")
    deadline = time.monotonic() + 15
    while True:
        with source.data() as db:
            lead_cache.recover_in_db(db, LeadWake.pid_alive)
            if lead_reset_state.blocks_wakes(db, who, time.time()):
                raise No("lead clear or restore is pending. Read notices after aem lead-restore")
            if not read(db, "lead_send_active"):
                value(db, "lead_send_active", {"who": who, "kind": "reading", "pid": os.getpid()})
                break
        if time.monotonic() >= deadline:
            raise No("lead delivery is still in progress; try notices again")
        time.sleep(0.05)
    try:
        yield
    finally:
        with source.data() as db:
            active = read(db, "lead_send_active") or {}
            if active.get("kind") == "reading" and active.get("pid") == os.getpid() and active.get("who") == who:
                value(db, "lead_send_active", {})


def _send_cache_line(cfg, who, seen, kind, expiry, *, owner=inline):
    import subprocess
    from domain.values import ActionKind, FixedLine
    source = _configured()
    action = ActionKind.COMPACT if kind == "compact" else ActionKind.WAKE_LEAD
    line = FixedLine(action, who, program=os.path.abspath(source.program()), folder=folder())
    chosen = PROFILES.get(seen["agent"])
    if chosen and not chosen.external:
        def recheck():
            current_cfg = source.team()
            def read_state(db):
                return read(db, SERVER_PIN), read(db, "mode") == "live" and not LeadWake.waiter_alive(db, time.time())

            pin, live = transaction(source.data, owner, read_state)
            if current_cfg["meta"] != cfg["meta"] or not live or pin != seen["pin"][0] or window.server(current_cfg) != pin:
                raise ValueError("lead settings changed before Enter")
            current = _observe(current_cfg, who, seen["pane"], window.seats(current_cfg), pin)
            if not current or current["pin"] != seen["pin"] or current["state"] != "idle" or time.time() >= expiry:
                raise ValueError("lead changed before Enter")
        try:
            why = deliver_line(cfg, seen["pane"], line, before_enter=recheck,
                               seen={**seen, "session": seen["pin"][-1]}, agent=seen["agent"])
            if not why:
                return "sent"
            if why == session_delivery.UNCERTAIN:       # the unread notice must not send the same line again
                transaction(source.data, owner, lambda db: value(db, "lead_notice_uncertain", {"who": who}))
                owner(lambda: LeadWake()._record_blocked(time.time(), why))
            return "blocked" if why in session_delivery.UNSENT else "uncertain"
        except (ValueError, OSError, subprocess.SubprocessError):
            return "uncertain"
    return lead_input.send(seen["agent"], line, who, kind, seen.get("context_left"), source.program(), folder(),
                           log=lambda text: source.log(time.time(), text))


def _observe_reset(cfg, name, pane, seat, server):
    return lead_input.reset_observation(window.run, cfg, _observe(cfg, name, pane, seat, server), folder())


def _reset():
    source = _configured()
    return lead_reset.LeadReset(source.data, source.team, folder, source.program, _observe_reset,
                               window.server, window.seats, LeadWake.waiter_alive, _send_reset)


def reset_commands(cmd, who, arg):
    if cmd in ("clear", "lead-restore"):
        lead_only(_configured().team(), who, "manage a lead checkpoint")
        lead_cache.recover(_configured().data, LeadWake.pid_alive)
    return _reset().command(cmd, who, arg, time.time())


def _send_reset(cfg, who, seen, line, ready, authorized):
    import subprocess
    if seen["agent"] == "codex":
        return codex_reset(folder(), who, seen, line, ready, authorized)
    if seen["agent"] != "claude":
        return lead_input.reset(window.run, cfg, seen, line, ready, authorized, folder())
    pane = seen["pane"]

    def before_enter():
        if not ready() or not authorized():
            raise ValueError("lead checkpoint changed before Enter")

    try:
        why = claude_input.checkpoint(_session_io, window.run, cfg, pane, line, before_enter, seen, folder())
    except (ValueError, OSError, subprocess.SubprocessError):
        return "uncertain"
    return "sent" if not why else "blocked" if why in session_delivery.UNSENT else "uncertain"


def _cache_step(cfg, now, *, owner=inline):
    source = _configured()
    owner(lambda: lead_cache.recover(source.data, LeadWake.pid_alive))

    def expire(db):
        lead_cache.expire_notices(db, now)
        return lead_reset_state.log_stalled(db, now)

    for who, reason in transaction(source.data, owner, expire):
        source.log(now, f"LEAD-RESET {who} stalled: {reason}")
    readings = lead_cache.observe_round(source.data, cfg, window.server, window.seats, _observe, now, owner=owner)
    if readings is not None:
        transaction(source.data, owner, lambda db: lead_low_context.track(db, source.team(), readings, now))
        if who := lead_refresh.cycle(_reset(), source, cfg, readings, now, window, owner=owner):
            owner(lambda: _reset_delivered(source, who))
            return who
    for who in cfg["meta"].get("lead_panes", {}):
        for kind in ("compact", "alert"):
            claim = lead_cache.claim(source.data, source.team, window.server, window.seats, _observe,
                                     LeadWake.waiter_alive, now, who, kind, owner=owner)
            if claim:
                send = _send_cache_line if owner is inline else partial(_send_cache_line, owner=owner)
                lead_cache.deliver_claim(source.data, source.team, window.server, window.seats, _observe,
                                         send, LeadWake.waiter_alive, time.time, claim, owner=owner)
                return who
    return None


def _reset_delivered(source, who):
    now = time.time()
    with source.data() as db:
        lead_cache.mark_turn(db, who, now, upkeep=True)
        record = lead_reset_state.item(db, who)
    phase = record["phase"]
    if phase in lead_reset_state.RECOVERY:
        stage = "before" if phase == "clearing" else "after"
        source.log(now, f"LEAD-RESET {who} {phase} {record.get('result', 'uncertain')} "
                        f"{stage} {lead_reset_state.format_metrics(record.get(stage, {}))}")


def _external_notice_step(cfg, checks, now, *, owner=inline):
    source = _configured()
    for who in cfg["meta"].get("lead_panes", {}):
        claim = lead_cache.claim_notice(source.data, source.team, window.server, window.seats, _observe, checks, now, who, owner=owner)
        if claim:
            send = _send_cache_line if owner is inline else partial(_send_cache_line, owner=owner)
            result = lead_cache.deliver_notice(source.data, source.team, window.server, window.seats, _observe,
                                               send, checks, time.time, claim, owner=owner)
            if result != "unavailable":     # nothing was sent, so another lead may get it
                return who
    return None
