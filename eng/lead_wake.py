"""Reaching the lead directly from the loop: types one fixed command into the lead's idle pane when notices wait."""
import os, time
from dataclasses import dataclass
from typing import Callable

from domain.errors import No
from domain.team import lead_only
from engine import lead_policy
from engine.lead_delivery import DeliveryIO, LeadDelivery, WakeChecks
from store import notices as notice_store
from store.db import folder
from store.state import read, value

import window

RETRY_FIRST = 300               # 5 min after first try if still unread
RETRY_AGAIN = 600               # 10 min between later tries
ALARM_TRIES = 3                 # after 3 unread tries, dashboard shows red
BLOCKED_ALARM = 600             # after 10 min unable to type, dashboard shows red with reason
WAIT_ALIVE = 60                 # max seconds since eng wait's last heartbeat before it counts as dead


@dataclass(frozen=True)
class LeadSource:
    data: Callable
    team: Callable
    program: Callable
    probe: Callable
    log: Callable
    notice_age: Callable
    beat_age: Callable
    report_notices: Callable


_source = None


def bind(source):
    global _source
    _source = source


def _configured():
    if _source is None:
        raise No("lead notice delivery needs eng startup")
    return _source


def _delivery_io():
    source = _configured()
    return DeliveryIO(data=source.data, team=source.team, folder=folder, program=source.program(),
                      server=window.server, seats=window.seats, probe=source.probe,
                      type_line=window.type_line, log=source.log)


class LeadWake:
    """Delivers waiting lead notices by typing one fixed command into an idle lead pane."""

    @staticmethod
    def pid_alive(pid):
        """True when a process with this PID exists."""
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False

    @classmethod
    def waiter_alive(cls, db, now=None):
        """True only when the current eng wait has a fresh heartbeat and a living process."""
        now = time.time() if now is None else now
        heartbeat = read(db, "waiter_live")
        if not isinstance(heartbeat, dict) or not heartbeat.get("id") or heartbeat["id"] != read(db, "waiter"):
            return False
        return lead_policy.waiter_alive(heartbeat, now, WAIT_ALIVE, cls.pid_alive)

    @staticmethod
    def waiting_notices(db, now=None):
        """(count, oldest_at) of unread notices waiting for the lead right now."""
        now = time.time() if now is None else now
        return notice_store.waiting(db, read(db, "mode") != "live", now - _configured().notice_age())

    @staticmethod
    def due(state, now):
        """True when the next wake attempt is due (immediate on try 1, 5m after try 1, 10m after try 2+)."""
        return lead_policy.retry_due(state, now, RETRY_FIRST, RETRY_AGAIN)

    @classmethod
    def status(cls, db, now=None):
        """Snapshot of lead-wake state for eng status and the dashboard."""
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
        }

    @classmethod
    def read_notices(cls, who):
        """Returns unread lead notices immediately without waiting or taking over eng wait."""
        source = _configured()
        cfg = source.team()
        lead_only(cfg, who, "read notices")
        now = time.time()
        with source.data() as db:
            beat = read(db, "beat") or 0
            mode = read(db, "mode")
            if not (beat and abs(now - beat) <= source.beat_age() and mode != "off"):
                source.report_notices(db, cfg, now)
            return notice_store.unread(db, mode != "live")

    @classmethod
    def mark_read(cls, notices):
        """Marks notices as told and resets wake retries once the lead reads them."""
        now = time.time()
        with _configured().data() as db:
            notice_store.mark_read(db, (n.get("id") for n in notices), now)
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

    def step(self, cfg, seat, now):
        """Track lead availability and send the fixed notices command when due."""
        checks = WakeChecks(lead_order=self._lead_order, waiter_alive=self.waiter_alive,
                            waiting_notices=self.waiting_notices, due=self.due, record_blocked=self._record_blocked)
        return LeadDelivery(_delivery_io(), checks).step(cfg, seat, now)
