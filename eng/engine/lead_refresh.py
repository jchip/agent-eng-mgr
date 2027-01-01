"""Drive an owned lead through the existing checkpoint and exact relaunch."""
from dataclasses import dataclass, replace
import os
import subprocess
import time
import uuid
from types import ModuleType
from typing import Callable

from agents import shell
from domain.errors import No
from domain.team import lead_pane
from domain.values import ActionKind as Action
from store.state import read, value
from . import assistant_refresh, lead_relaunch, lead_reset_state as state
from .lead_reset import LeadReset
from .delivery_workers import inline

QUIET = 15 * 60
ACTIVE = "lead_send_active"


def cycle(reset, source, cfg, readings, now, window, *, owner=inline):
    """Run one refresh or an ordinary reset. A refresh can reconcile even with no readable pane."""
    from agents import lead_input

    driver = None
    if source.refresh_launch:
        launch, alone = source.refresh_launch()
        io = lead_relaunch.RelaunchIO(launch, window, reset.data, reset.team, reset.observe)
        driver = Driver(reset, io, assistant_refresh, alone, source.log)
    with source.data() as db:
        records = read(db, state.STATE) or {}
    active = {who for who, item in records.items() if item.get("phase") in ("saved", *state.RECOVERY)}
    active.update(cfg.get("limits", {}).get("lead_clear_tokens", {}))
    leads = {}
    for who, seen in (readings or {}).items():
        record = records.get(who, {})
        # An adapter's own probe runs only for a lead that has something to reconcile or is due.
        if (who in active or record.get("refresh") and record.get("phase") == "requested"
                or driver and driver.candidate(cfg, who, record, now)):
            seen = lead_input.reset_observation(window.run, cfg, seen, reset.folder())
        leads[who] = seen
    if driver and (who := driver.step(cfg, leads, now)):
        return who
    for who, seen in leads.items():
        if who in active and reset.step(who, seen, time.time, owner=owner):
            return who


def quiet(window, cfg, now):
    activity = window.client_activity(cfg)
    return activity is not None and all(now - last >= QUIET for last in activity)


def _same_process(record, process):
    return [record.get("pid"), record.get("birth")] == process


def _clear_to_deliver(db, who, seen):
    compact = (read(db, "lead_compact_requests") or {}).get(who, {})
    chat = (read(db, "chat_wakes") or {}).get(who, {})
    return (seen.get("reset_idle") is not False and not read(db, "lead_notice_uncertain")
            and chat.get("status") != "sending" and compact.get("status") != "sending"
            and not (compact.get("status") == "pending" and not compact.get("automatic"))
            and not (compact.get("uncertain") and compact.get("pin") == seen["pin"]))


@dataclass(frozen=True)
class RefreshReset(LeadReset):
    driver: object

    def _action(self, db, cfg, who, seen, record, now):
        phase = record.get("phase")
        process = self.driver.process(who)
        if record.get("refresh") == process and phase == "cancelled":
            return None
        cooldown = {} if phase == "failed" and record.get("refresh") and record["refresh"] != process else record
        if not self._idle(db, cfg, who, seen, cooldown, now) or not _clear_to_deliver(db, who, seen):
            return None
        if not quiet(self.driver.io.window, cfg, now):
            return None
        if record.get("refresh") and phase in ("requested", "saved", *state.RECOVERY):
            if not self.driver.claimed(db, who, record["refresh"]):
                return None
            if phase == "clearing" and (new := record.get("refresh_started")):
                if state.blank(seen) and seen["session"] == new["session"] and self.driver.owns(cfg, who, seen, new["process"]):
                    return Action.LEAD_RESTORE
            if (phase == "saved" and state.recent(record, now) and state.identity(seen) == record["identity"]
                    and state.guard(db, who) == record["guard"] and self._save_turn(who, record, seen)
                    and seen.get("asked") == record.get("asked") and state.turn(seen) == record["turn"]
                    and state.valid_file(record) and self.driver.owns(cfg, who, seen, record["refresh"])):
                return Action.CLEAR
            return None
        if phase in ("requested", "saved", *state.RECOVERY) or not state.turn(seen):
            return None
        claims = self.driver.claims
        if (process and claims.age(seen["_model_identity"][:2], now) >= claims.MAX_AGE and self.driver.owns(cfg, who, seen, process)
                and all(owner == who for owner in state.held_owners(db, now))
                and not (claims.holder(db) and not self.driver.claimed(db, who, process))
                and not claims.failure(db, who, process)):
            return Action.LEAD_SAVE

    def _reserve(self, db, who, previous, seen, action, at):
        if action != Action.LEAD_SAVE:
            return super()._reserve(db, who, previous, seen, action, at)
        cfg, process = self.team(), self.driver.process(who)
        if not process or not self.driver.owns(cfg, who, seen, process):
            raise No("cannot verify ownership before the lead save")
        self.driver.claims.claim(db, who, "lead", process, at, self.driver.io.launch.records(), self.driver.alone)
        record = dict(super()._reserve(db, who, previous, seen, action, at), refresh=process)
        state.put(db, state.STATE, who, record)
        return record

    def _finish(self, db, who, previous, record, action, result, now):
        if action == Action.LEAD_SAVE and result == "blocked":
            self.driver.failed(db, who, record, now, "could not submit lead-save")
            return
        super()._finish(db, who, previous, record, action, result, now)
        current = state.item(db, who)
        if current.get("problem"):
            self.driver.failed(db, who, current, now, current["problem"])


@dataclass(frozen=True)
class Driver:
    reset: LeadReset
    io: lead_relaunch.RelaunchIO
    claims: ModuleType
    alone: Callable
    log: Callable
    clock: Callable = time.time

    def process(self, who):
        record = self.io.launch.records().get("panes", {}).get(who, {})
        if record.get("birth"):
            return [record["pid"], record["birth"]]

    def owns(self, cfg, who, seen, process):
        pane, launch = lead_pane(cfg, who), self.io.launch.records()
        record = launch.get("panes", {}).get(who, {})
        return bool(pane and pane == seen["pane"] and record.get("shell") and record.get("prompt")
                    and _same_process(record, process) and self.io.launch.verified(cfg, launch, who, pane,
                                                                                 self.io.launch.panes(cfg))
                    and lead_relaunch._below(seen["_model_identity"][0], process[0]))

    def candidate(self, cfg, who, record, now):
        """An owned lead that is old enough for a new refresh. Launch records and the pane say so."""
        try:
            pane, process = lead_pane(cfg, who), self.process(who)
            if (not pane or not process or self.claims.age(process, now) < self.claims.MAX_AGE
                    or record.get("phase") == "cancelled" and record.get("refresh") == process):
                return False
            with self.reset.data() as db:
                if self.claims.failure(db, who, process):
                    return False
            return self.io.launch.verified(cfg, self.io.launch.records(), who, pane, self.io.launch.panes(cfg))
        except (No, OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError):
            return False

    def claimed(self, db, who, process):
        item = self.claims.holder(db) or {}
        return (item.get("who"), item.get("role"), item.get("process")) == (who, "lead", process)

    def failed(self, db, who, record, now, reason):
        phase = record["phase"] if record["phase"] in state.RECOVERY else "failed"
        state.put(db, state.STATE, who, dict(record, phase=phase, problem=reason, logged_problem=reason))
        if self.claims.fail(db, who, record["refresh"], reason, now):
            try:
                self.log(now, f"LEAD-REFRESH {who}: {reason}")
            except OSError:
                pass  # The durable failure still prevents a retry.

    def step(self, cfg, readings, now):
        reset = RefreshReset(**vars(self.reset), driver=self)
        for who in cfg["meta"].get("lead_panes", {}):
            seen = readings.get(who)
            try:
                if self._advance(reset, cfg, who, seen, now):
                    return who
            except (No, OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError) as exc:
                self._refused(who, now, str(exc))

    def _advance(self, reset, cfg, who, seen, now):
        with reset.data() as db:
            record = state.item(db, who)
            if read(db, "mode") != "live" or read(db, ACTIVE):
                return False
            if record.get("refresh") and record["phase"] in ("requested", "saved", *state.RECOVERY):
                if record.get("problem"):
                    return False
                if state.guard(db, who).get("active"):
                    self.failed(db, who, record, now, "the lead reset guard is active")
                    return False
                if self._stalled(db, cfg, who, record, seen, now):
                    return False
            elif self._due(db, cfg, who, seen, record, now):
                return False
        if record.get("refresh") and record["phase"] == "clearing" and not record.get("refresh_started"):
            return self._restart(reset, cfg, who, seen, record, now)
        if seen and seen["agent"] == "claude" and self.io.window.input_line(cfg, seen["pane"]) != "":
            return False
        return seen and reset.step(who, seen, self.clock)

    def _due(self, db, cfg, who, seen, record, now):
        if not state.identity(seen) or record.get("phase") in ("requested", "saved", *state.RECOVERY):
            return True
        process = self.process(who)
        try:
            due = self.claims.age(seen["_model_identity"][:2], now) >= self.claims.MAX_AGE
        except (TypeError, ValueError, IndexError):
            return True
        if not due and record.get("refresh_due"):       # another process runs, so the old reason is over
            state.put(db, state.STATE, who, {k: v for k, v in record.items() if k != "refresh_due"})
        if not due or (record.get("phase") == "cancelled" and record.get("refresh") == process):
            return True
        reason = None
        if not process or not self.owns(cfg, who, seen, process):
            reason = "AEM cannot verify ownership of this lead"
        elif left := shell.left_behind(self.io.launch.records()["panes"][who]["shell"]["pid"], process[0]):
            reason = f"process {left[0]} would outlive the lead and keep its terminal busy"
        elif state.guard(db, who).get("active"):
            reason = "the lead reset guard is active"
        elif not self.reset._idle(db, cfg, who, seen, {}, now) or not _clear_to_deliver(db, who, seen):
            reason = "waiting for the lead to be idle with no draft, dialog or pending delivery"
        elif seen["agent"] == "claude" and self.io.window.input_line(cfg, seen["pane"]) != "":
            reason = "waiting for an empty lead composer"
        elif not state.turn(seen):
            reason = "waiting to verify the current lead turn"
        elif not quiet(self.io.window, cfg, now):
            reason = "waiting to verify 15 minutes of terminal inactivity"
        elif self.claims.holder(db) or state.held_owners(db, now):
            reason = "waiting for the current assistant refresh or lead clear to finish"
        if reason and record.get("refresh_due") != reason:
            state.put(db, state.STATE, who, {"phase": "due", **record, "refresh_due": reason})
        return bool(reason or self.claims.failure(db, who, process))

    def _stalled(self, db, cfg, who, record, seen, now):
        phase = record["phase"]
        reason = None
        if phase in ("requested", "saved") and not state.recent(record, now):
            reason = "lead save or clear expired before a verified submission"
        elif "file_identity" in record and not state.valid_file(record):
            reason = "the saved lead handoff is missing or changed"
        elif phase in state.RECOVERY and self._past_deadline(db, cfg, who, record, seen, now):
            reason = ("the lead has not acknowledged lead-restore" if phase == "restoring" else
                      "cannot verify the cleared or resumed lead; use lead-restore after manual recovery")
        if reason:
            self.failed(db, who, record, now, reason)
        return bool(reason)

    def _past_deadline(self, db, cfg, who, record, seen, now):
        if record["phase"] == "restoring":
            return now - record["restore_at"] >= state.STALL_AGE
        if record.get("refresh_token") and not record.get("refresh_started"):
            return False                    # durable launch evidence can be reconciled after downtime
        if now - record.get("refresh_started_at", record["clear_at"]) < state.STALL_AGE:
            return False
        if (not self.reset._idle(db, cfg, who, seen, record, now) or not state.blank(seen)
                or not _clear_to_deliver(db, who, seen) or not quiet(self.io.window, cfg, now)):
            return True
        if new := record.get("refresh_started"):
            return seen["session"] != new["session"] or not self.owns(cfg, who, seen, new["process"])
        return not state.new_session(record, seen)

    def _restart(self, reset, cfg, who, seen, record, now):
        io = self.io
        fenced = dict(who=who, kind=lead_relaunch.FENCE, pid=os.getpid())
        with self.alone():
            with reset.data() as db:
                if (read(db, "mode") != "live" or read(db, ACTIVE) or state.item(db, who) != record
                        or reset.team() != cfg or not self.claimed(db, who, record["refresh"])
                        or not state.valid_file(record)):
                    return False
                if not record.get("refresh_token"):
                    if (not reset._idle(db, cfg, who, seen, record, now) or not state.new_session(record, seen)
                            or not state.blank(seen) or not _clear_to_deliver(db, who, seen)
                            or not quiet(io.window, cfg, now)):
                        return False
                    record = dict(record, refresh_token=uuid.uuid4().hex, refresh_session=seen["session"])
                    state.put(db, state.STATE, who, record)
                value(db, ACTIVE, fenced)
            try:
                resumed = self._relaunch(cfg, who, record)
                with reset.data() as db:
                    if state.item(db, who) == record and read(db, ACTIVE) == fenced:
                        state.put(db, state.STATE, who, dict(record, refresh_started=resumed, refresh_started_at=now))
                return True
            finally:
                with reset.data() as db:
                    if read(db, ACTIVE) == fenced:
                        value(db, ACTIVE, {})

    def _relaunch(self, cfg, who, record):
        io = replace(self.io, quiet=lambda current: quiet(self.io.window, current, self.clock()))
        launch = io.launch.records()
        if attempt := launch.get("relaunch", {}).get(who):
            if (attempt.get("token"), attempt.get("session")) != (record["refresh_token"], record["refresh_session"]):
                raise No("the recorded lead relaunch belongs to another attempt")
            return lead_relaunch.start(io, who)
        if not _same_process(launch.get("panes", {}).get(who, {}), record["refresh"]):
            return lead_relaunch.recovered(io, cfg, who, launch, record)
        lead_relaunch.stop(io, who)
        return lead_relaunch.start(io, who)

    def _refused(self, who, now, reason):
        with self.reset.data() as db:
            record = state.item(db, who)
            if record.get("refresh") and record.get("phase") in ("requested", "saved", *state.RECOVERY):
                if not record.get("problem") and self.claimed(db, who, record["refresh"]):
                    self.failed(db, who, record, now, reason)
            elif record.get("refresh_due") != reason:
                state.put(db, state.STATE, who, {"phase": "due", **record, "refresh_due": reason})
