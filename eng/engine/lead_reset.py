"""Checkpoint an opted-in lead and restore it through a fixed command."""
from dataclasses import dataclass
import os
from typing import Callable
import uuid

from domain.errors import No
from domain.team import lead_only, lead_pane
from domain.values import ActionKind as Action, FixedLine
from store.state import SERVER_PIN, read, value
from .lead_reset_state import (CLAIM_AGE, GUARDS, RECOVERY, RETRY_LIMIT, STATE, blocks_wakes, guard as _guard,
                               handoff, item as _item, metrics, put as _put, recent as _recent,
                               valid_file as _valid_file, identity as _identity, turn as _turn,
                               blank as _blank, last_clear as _last_clear, new_session as _new_session)


def _limit(cfg, who):
    return cfg.get("limits", {}).get("lead_clear_tokens", {}).get(who)


def blocks_upkeep(db, cfg, who, now):
    """Give checkpoint and recovery priority over the ordinary lead wakes."""
    if blocks_wakes(db, who, now):
        return True
    if not _limit(cfg, who):
        return False
    record = _item(db, who)
    return (_recent(record, now) and _guard(db, who) == record.get("guard")
            and record.get("phase") in ("requested", "saved"))


@dataclass(frozen=True)
class LeadReset:
    data: Callable
    team: Callable
    folder: Callable
    program: Callable
    observe: Callable
    server: Callable
    seats: Callable
    waiter_alive: Callable
    send: Callable

    def _seen(self, db, cfg, who):
        pane, pin = lead_pane(cfg, who), read(db, SERVER_PIN)
        if pane and read(db, "mode") == "live" and pin and self.server(cfg) == pin:
            return self.observe(cfg, who, pane, self.seats(cfg), pin)

    def line(self, action, who):
        return FixedLine(action, who, program=os.path.abspath(self.program()), folder=self.folder())

    def command(self, cmd, who, arg, now):
        with self.data() as db:
            cfg = self.team()
            lead_only(cfg, who, "manage a lead checkpoint")
            if cmd == "lead-guard":
                guard = _guard(db, who)
                enabled = arg == "start"
                if bool(guard.get("active")) != enabled:
                    _put(db, GUARDS, who, dict(active=enabled, generation=uuid.uuid4().hex))
                return "Lead reset guard " + ("started." if enabled else "ended.")
            item = _item(db, who)
            if cmd == "lead-restore":
                return self._restore(db, cfg, who, item, now)
            if cmd == "clear":
                return self._manual(db, cfg, who, item, arg, now)
            seen = self._seen(db, cfg, who)
            if (not (_limit(cfg, who) or item.get("refresh")) or item.get("phase") != "requested" or not _recent(item, now)
                    or _guard(db, who) != item["guard"] or _identity(seen) != item["identity"]
                    or not self._save_turn(who, item, seen) or seen["state"] != "busy"):
                raise No("no current lead save request in this session")
            name = item["file"]
            if arg is None:
                wait = ("If you are waiting for an owner answer, run aem lead-guard start and end your turn.\n"
                        if item.get("refresh") else "")
                return (wait + f"Write a new handoff to {name}. Include open work, decisions, remaining steps, "
                        "running operations and waits. Register it with\n"
                        f"  {self.line(Action.LEAD_SAVE, who).removeprefix('Run: ')} --file {name}\n"
                        "Then end your turn.")
            if os.path.abspath(arg) != name:
                raise No("use the handoff path from the current lead save request")
            identity = handoff(name)
            if not identity or os.path.islink(name) or not item["at"] <= identity[2] / 1e9 <= now:
                raise No("the lead handoff must be a fresh, nonempty file")
            _put(db, STATE, who, dict(item, phase="saved", file_identity=identity, asked=seen.get("asked"), turn=_turn(seen)))
            return "Lead handoff registered. End your turn now."

    def _save_turn(self, who, item, seen):
        at = int(item["at"]) if seen["agent"] == "agy" else item["at"]
        prior_turn = item.get("prior_turn")
        return (seen.get("lead_checkpoint_prompt") == self.line(Action.LEAD_SAVE, who)
                and (prior_turn is None or prior_turn != _turn(seen))
                and (seen["agent"] == "codex" or at <= (seen.get("asked") or 0)))

    def _restore(self, db, cfg, who, record, now):
        phase = record.get("phase")
        if not _valid_file(record) or phase not in (*RECOVERY, "restored"):
            raise No("no verified lead handoff to restore")
        seen = self._seen(db, cfg, who)
        active = read(db, "lead_send_active") or {}
        if phase in RECOVERY and active.get("who") == who and active.get("kind") in ("reset", "refresh"):
            raise No("lead checkpoint delivery is in progress")
        identity = _identity(seen)
        if phase in RECOVERY and identity and identity[-1] != record["identity"][-1]:
            # An explicit restore can recover the registered handoff into a verified replacement pane.
            if _blank(seen) or seen.get("lead_checkpoint_prompt") == self.line(Action.LEAD_RESTORE, who):
                finished = dict(record, phase="restored", restored_identity=_identity(seen),
                                restore_at=record.get("restore_at", now), after=record.get("after", metrics(seen)),
                                last_clear=_last_clear(record, now))
                finished.pop("problem", None)
                _put(db, STATE, who, finished)
                self._release_refresh(db, who, record)
                phase = "restored"
        if phase != "restored":
            return f"Handoff at {record['file']}. Run aem lead-restore in a verified fresh lead session to resume wakes."
        return f"Read your lead handoff at {record['file']}. Continue the open work and reconcile the lead notices."

    def _manual(self, db, cfg, who, record, arg, now):
        phase = record.get("phase")
        if phase in RECOVERY:
            raise No("a clear may already have run. Resume with aem lead-restore")
        if arg is True:
            if phase not in ("requested", "saved", "failed"):
                raise No("no pending lead clear to cancel")
            cancelled = dict(record, phase="cancelled")
            cancelled.pop("problem", None)
            _put(db, STATE, who, cancelled)
            self._release_refresh(db, who, record)
            return "Lead clear cancelled."
        if record.get("refresh") and phase in ("requested", "saved"):
            raise No("a lead refresh is preparing a clear. Use aem clear --cancel first")
        guard = _guard(db, who)
        if guard.get("active"):
            raise No("the lead reset guard is active")
        if (read(db, "lead_notice_uncertain") or {}).get("who") == who:
            raise No("read the lead notices first to resolve the previous delivery")
        seen = self._seen(db, cfg, who)
        if not _identity(seen):
            raise No("the lead session or terminal is not verified for clearing")
        if seen.get("background"):
            raise No("the lead has background work running")
        if seen["state"] not in ("idle", "busy") or seen.get("draft") or seen.get("dialog"):
            raise No("the lead has a draft, dialog, or unreadable composer")
        turn = _turn(seen)
        if turn is None:
            raise No("the lead's most recent input could not be verified")
        file = os.path.abspath(arg)
        identity = handoff(file)
        if not identity:
            raise No("the handoff must be a readable, nonempty regular file")
        if not record.get("last_clear", 0) < identity[2] / 1e9 <= now:
            raise No("the handoff must be written after the last clear and before this request")
        _put(db, STATE, who, dict(phase="saved", at=now, manual=True, guard=guard, identity=_identity(seen),
                                 turn=turn, file=file, file_identity=identity, last_clear=record.get("last_clear", 0)))
        return "Lead clear requested. End the turn or run aem clear --cancel before delivery."

    def _idle(self, db, cfg, who, seen, record, now):
        return not (not _identity(seen) or lead_pane(cfg, who) != seen["pane"] or seen["state"] != "idle"
                or seen.get("hook_state") == "busy" or seen.get("background")
                or seen.get("draft") or seen.get("dialog") or _guard(db, who).get("active")
                or ((read(db, "waiter_live") or {}).get("who") in (None, who) and self.waiter_alive(db, now))
                or record.get("problem") or now < record.get("retry_at", 0))

    def _action(self, db, cfg, who, seen, record, now):
        """Choose one action from current evidence. A possible submission is never repeated."""
        if record.get("refresh") and record.get("phase") in ("requested", "saved", *RECOVERY):
            return None
        if not self._idle(db, cfg, who, seen, record, now):
            return None
        identity, guard = _identity(seen), _guard(db, who)
        phase, previous = record.get("phase"), record.get("identity")
        if phase in RECOVERY:
            if phase == "clearing" and _valid_file(record) and _new_session(record, seen) and _blank(seen):
                return Action.LEAD_RESTORE
            return None
        if seen.get("reset_idle") is False or (read(db, "chat_wakes") or {}).get(who, {}).get("status") == "sending":
            return None
        if record.get("manual") and phase == "saved":
            if (_recent(record, now) and guard == record["guard"] and previous == identity
                    and _turn(seen) == record["turn"] and _valid_file(record)):
                return Action.CLEAR
            return None
        return self._automatic(db, cfg, who, seen, record, now, identity, guard)

    def _automatic(self, db, cfg, who, seen, record, now, identity, guard):
        limit, tokens = _limit(cfg, who), metrics(seen)["tokens"]
        if not limit or type(tokens) is not int or tokens < limit:
            return None
        compact = (read(db, "lead_compact_requests") or {}).get(who, {})
        if (compact.get("status") == "sending"
                or compact.get("status") == "pending" and not compact.get("automatic")
                or compact.get("uncertain") and compact.get("pin") == seen["pin"]
                or read(db, "lead_notice_uncertain")):
            return None
        phase = record.get("phase")
        if record.get("identity") == identity:
            if (phase == "saved" and _recent(record, now) and guard == record["guard"] and _valid_file(record)
                    and self._save_turn(who, record, seen) and seen.get("asked") == record.get("asked")
                    and _turn(seen) == record.get("turn", _turn(seen))):
                return Action.CLEAR
            return None
        if phase == "restored" and identity == record.get("restored_identity") and seen.get("user_prompt") is not True:
            if seen.get("lead_checkpoint_prompt") != self.line(Action.WAKE_LEAD, who):
                return None
        if seen.get("nonempty") and seen.get("reset_blank") is not True:
            return Action.LEAD_SAVE

    def _expire_manual(self, db, who, record, seen, now):
        if not record.get("manual") or record.get("phase") != "saved":
            return False
        problem = None
        if not _recent(record, now):
            problem = "the manual clear request expired"
        elif _guard(db, who) != record["guard"]:
            problem = "the lead reset guard changed after the request"
        elif not _valid_file(record):
            problem = "the saved handoff is missing or changed"
        elif _identity(seen) and _identity(seen) != record["identity"]:
            problem = "the lead session changed after the request"
        elif _identity(seen) and _turn(seen) is not None and _turn(seen) != record["turn"]:
            problem = "the lead received new input after the request"
        if problem:
            _put(db, STATE, who, dict(record, phase="failed", problem=problem))
        return bool(problem)

    def _release_refresh(self, db, who, record):
        if process := record.get("refresh"):
            from . import assistant_refresh

            assistant_refresh.release(db, who, process)

    def step(self, who, seen, now):
        """Reserve durably, reload under the write lock, and hold it through the guarded send."""
        with self.data() as db:
            cfg, at = self.team(), now()
            if read(db, "lead_send_active") or read(db, "mode") != "live":
                return False
            previous = _item(db, who)
            if self._expire_manual(db, who, previous, seen, at):
                return False
            action = self._action(db, cfg, who, seen, previous, at)
            if not action:
                return False
            line = self.line(action, who)
            if action != Action.CLEAR:
                item = self._reserve(db, who, previous, seen, action, at)
            active = {"who": who, "kind": "reset", "pid": os.getpid(), "until": at + CLAIM_AGE}
            value(db, "lead_send_active", active)
        if action == Action.CLEAR:
            item = self._arm_clear(who, previous, seen, active, now())
            if not item:
                return False
        return self._deliver(cfg, who, seen, now, previous, action, line, item, active)

    def _arm_clear(self, who, previous, seen, active, now):
        """Leave a cancellable request until immediately before the durable submission record."""
        with self.data() as db:
            if read(db, "lead_send_active") != active:
                return None
            if _item(db, who) != previous or now >= active["until"]:
                value(db, "lead_send_active", {})
                return None
            return self._reserve(db, who, previous, seen, Action.CLEAR, now)

    def _deliver(self, cfg, who, seen, now, previous, action, line, item, active):
        with self.data() as db:
            if read(db, "lead_send_active") != active:
                return False
            if now() >= active["until"]:
                value(db, "lead_send_active", {})
                return False

            def ready():
                cfg_now = self.team()
                current = self._seen(db, cfg_now, who)
                return (cfg_now == cfg and authorized() and _identity(current) == _identity(seen)
                        and self._action(db, cfg_now, who, current, previous, now()) == action)

            def authorized():
                guard = _guard(db, who)
                permission = (not guard.get("active") if action == Action.LEAD_RESTORE
                              else guard == item["guard"] and _recent(item, now()))
                return (permission and self.team() == cfg and lead_pane(cfg, who) == seen["pane"]
                        and (action == Action.LEAD_SAVE or _valid_file(item)))

            result = self.send(cfg, who, seen, line, ready, authorized) if ready() else "blocked"
            self._finish(db, who, previous, item, action, result, now())
            value(db, "lead_send_active", {})
        return result != "blocked"

    def _reserve(self, db, who, previous, seen, action, at):
        if action == Action.LEAD_SAVE:
            record = dict(phase="requested", at=at, identity=_identity(seen), guard=_guard(db, who),
                          last_clear=previous.get("last_clear", 0), prior_turn=_turn(seen),
                          file=os.path.join(self.folder(), f"lead-handoff-{who}-{uuid.uuid4().hex}.md"))
        elif action == Action.CLEAR:
            record = dict(previous, phase="clearing", clear_at=at, before=metrics(seen))
        else:
            record = dict(previous, phase="restoring", restored_identity=_identity(seen), restore_at=at,
                          after=metrics(seen), last_clear=_last_clear(previous, at))
        _put(db, STATE, who, record)
        return record

    def _finish(self, db, who, previous, record, action, result, now):
        if result != "blocked":
            record["result"] = result
            if action == Action.CLEAR:
                record["last_clear"] = now
            _put(db, STATE, who, record)
            return
        if action == Action.LEAD_SAVE:
            _put(db, STATE, who, previous)
            return
        key = "clear_tries" if action == Action.CLEAR else "restore_tries"
        tries = previous.get(key, 0) + 1
        record = dict(previous, retry_at=now + CLAIM_AGE, **{key: tries})
        if tries >= RETRY_LIMIT:
            if action == Action.CLEAR:
                record.update(phase="failed", problem="could not submit the lead clear")
            else:
                record["problem"] = "could not submit the lead restore command"
        _put(db, STATE, who, record)
