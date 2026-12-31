"""Recheck and deliver a fixed lead wake under the caller's write lock."""
from collections.abc import Callable
from dataclasses import dataclass
import os
import re

from agents.session_delivery import UNCERTAIN
from agents.terminal_observe import name as terminal_name
from domain.assistants import PROFILES, profile
from domain.usage import counted
from domain.values import ActionKind, FixedLine, PLAIN
from store.state import SERVER_PIN, read, value
from .lead_policy import pane_obstacle, reset_attempts
from . import lead_cache, lead_reset


@dataclass(frozen=True)
class DeliveryIO:
    data: Callable
    team: Callable
    folder: Callable
    program: str
    server: Callable
    seats: Callable
    probe: Callable
    type_line: Callable
    log: Callable


@dataclass(frozen=True)
class WakeChecks:
    lead_order: Callable
    waiter_alive: Callable
    waiting_notices: Callable
    due: Callable
    record_blocked: Callable


RESTARTED = "restarted; run aem start --from LEAD from the live lead pane, or verify panes and run aem config"


def member_names(cfg):
    return set(cfg["members"]) | {m["name"] for m in cfg["members"].values()}


class LeadDelivery:
    def __init__(self, io, checks):
        self.io, self.checks = io, checks

    def step(self, cfg, seat, now):
        panes = cfg["meta"].get("lead_panes") or {}
        if not panes:
            return False
        with self.io.data() as db:
            if read(db, "mode") != "live":
                return False
            pin = read(db, SERVER_PIN)
            state = dict(read(db, "lead_wake") or {})
        server = self.io.server(cfg)
        probed = [(name, pane, self.io.probe(pane, seat)) for name in self.checks.lead_order(cfg, panes)
                  if (pane := panes.get(name)) and PLAIN.fullmatch(name)
                  and (chosen := PROFILES.get(cfg["meta"].get("lead_agents", {}).get(name, profile().name)))
                  and not chosen.external]
        if not probed or not self.track_availability(probed, state, now) or not self.ready(state, now):
            return False
        if not re.fullmatch(r"[\w./-]+", self.io.folder() + self.io.program):
            self.checks.record_blocked(now, "path has unsupported characters")
            return False
        if not server or server != pin:
            self.checks.record_blocked(now, f"{terminal_name(cfg)} {RESTARTED}")
            return False
        return self.try_panes(cfg, probed, pin, now)

    def track_availability(self, probed, state, now):
        if all(info.get("state") == "gone" for _, _, info in probed):
            name, pane, _ = probed[0]
            if not state.get("gone") or state.get("pane") != pane:
                state.update(gone=True, pane=pane)
                with self.io.data() as db:
                    value(db, "lead_wake", state)
                self.io.log(now, f"LEAD-GONE {name} ({pane}): lead pane is gone or its agent has ended")
            return False
        if state.get("gone"):
            name, pane, _ = next((n, p, i) for n, p, i in probed if i.get("state") != "gone")
            state.update(gone=False, pane=pane)
            with self.io.data() as db:
                value(db, "lead_wake", state)
            self.io.log(now, f"LEAD-BACK {name} ({pane}): lead pane is back")
        return True

    def ready(self, state, now):
        with self.io.data() as db:
            alive = self.checks.waiter_alive(db, now)
            count, _ = self.checks.waiting_notices(db, now)
            if alive or not count:
                if reset_attempts(state):
                    value(db, "lead_wake", state)
                return False
            return self.checks.due(state, now)

    def recheck_inbox(self, db, now):
        if (read(db, "mode") != "live" or self.checks.waiter_alive(db, now)
                or read(db, "lead_send_active") or read(db, "lead_notice_uncertain")):
            return None
        count, _ = self.checks.waiting_notices(db, now)
        current = dict(read(db, "lead_wake") or {})
        if not count or not self.checks.due(current, now):
            return None
        return current

    def try_panes(self, cfg, probed, pin, now):
        last_why = ""
        members = member_names(cfg)
        for name, pane, info in probed:
            last_why = pane_obstacle(pane, info, members)
            if last_why:
                continue
            with self.io.data() as db:
                state = self.recheck_inbox(db, now)
                if state is None:
                    return False
                current = self.io.team()
                if current["meta"] != cfg["meta"] or name not in current["meta"]["lead"]:
                    last_why = "lead settings changed"
                    break
                if read(db, SERVER_PIN) != pin or self.io.server(current) != pin:
                    last_why = f"{terminal_name(cfg)} {RESTARTED}"
                    break
                if lead_reset.blocks_upkeep(db, current, name, now):
                    last_why = "lead checkpoint is in progress"
                    continue
                members = member_names(current)
                delivered, last_why = self.deliver(db, cfg, name, pane, info, members, state, now)
            if delivered:
                text, tries = delivered
                self.io.log(now, f"WAKE-LEAD {name} ({pane}) try {tries}: {text}")
                return True
        self.checks.record_blocked(now, last_why or "no lead pane ready")
        return False

    def deliver(self, db, cfg, name, pane, info, members, state, now):
        again = self.io.probe(pane, self.io.seats(cfg))
        if again.get("_continuation") != info.get("_continuation"):
            return None, f"lead session in {pane} changed"
        why = pane_obstacle(pane, again, members, expected_session=info.get("session"))
        if why:
            return None, why
        text = FixedLine(ActionKind.WAKE_LEAD, name, program=os.path.abspath(self.io.program), folder=self.io.folder())
        recorded = []
        value(db, "lead_send_active", {"who": name, "kind": "notice", "pid": os.getpid()})

        def record():
            tries = (state.get("tries") or 0) + 1
            state.update(tries=tries, last_at=now, woke_at=now, gone=False, pane=pane, blocked_since=0, blocked_why="")
            value(db, "lead_wake", state)
            lead_cache.mark_wake(db, name, now)
            db.commit()
            recorded.append(tries)

        why = self.io.type_line(cfg, pane, text, before_enter=record, seen=again,
                                agent=cfg["meta"].get("lead_agents", {}).get(name))
        if why == UNCERTAIN:            # wait until the lead reads its notices
            value(db, "lead_notice_uncertain", {"who": name})
        value(db, "lead_send_active", {})
        if why:
            return None, why
        if not recorded:
            record()
        kind = "retry" if recorded[0] > 1 else "notice"
        value(db, "lead_wakes", counted(read(db, "lead_wakes"), now, name, kind))
        return (text, recorded[0]), ""
