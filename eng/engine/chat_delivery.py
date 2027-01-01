"""Run inbox wakes after the ordinary round's actions and lead wake."""
from dataclasses import dataclass, field
from functools import partial
import os
from time import time as time_now
from typing import Callable

from agents import lead_input, session_delivery
from domain.assistants import profile
from store import loop_notices
from . import async_dispatch, chat, chat_wake, embedded_runtime, remote_members, send_claims
from .delivery_workers import transaction


@dataclass
class InboxRound:
    dispatcher: object
    lead_step: Callable
    source: object
    placed: Callable
    server: Callable
    seats: Callable
    look: Callable
    observe_lead: Callable
    deliver_line: Callable
    channel: object
    busy: set = field(default_factory=set)
    worker: object = None

    def dispatch(self, seen, plan):
        actions = [n for n in plan.actions if n["types"]]
        self.busy.update(plan.restarted)
        members = {n["member"] for n in actions}
        pending = self.pending_members(actions)
        if self.worker:
            self.busy.update(members)
            # Hold the inbox until the ordinary worker has released its member and pane targets.
            followups = {who: partial(self.after_side_offer, seen, who) for who in members - pending - plan.restarted}
            return self.dispatcher.dispatch(seen, plan, followups=followups)
        self.busy.update(pending)
        return self.dispatcher.dispatch(seen, plan)

    def pending_members(self, actions):
        if not actions:
            return set()
        with self.source.data() as db:
            return {n["member"] for n in actions if not self.delivered_side_offer(db, n)}

    @staticmethod
    def delivered_side_offer(db, notice):
        """A stored side offer can still need a lead notice without needing member input."""
        if notice["types"] != "next" or not notice["key"].startswith("side "):
            return False
        saved = loop_notices.by_key(db, notice["key"])
        return bool(saved and saved["typed"] and not send_claims.claimed(db, saved))

    def after_side_offer(self, seen, who):
        self.busy.discard(who)
        self.schedule_chat(seen.cfg, seen.seat, seen.now, members=True, only=who)

    def wake(self, cfg, seat, now):
        if self.worker:
            return self.schedule(cfg, seat, now)
        if lead := self.lead_step(cfg, seat, now):
            self.busy.update((lead,) if isinstance(lead, str) else cfg["meta"]["lead"])
        try:
            return chat_wake.step(self.io(cfg), cfg, seat, now, busy_members=self.busy)
        except Exception:
            return []  # A failed inbox read must not expose chat or sender text.

    def io(self, cfg, owner=None):
        def current():
            if owner:
                latest = owner(self.source.team)
                common = self.dispatcher.command
                signs = common.dispatcher.gate.signs(latest)
                fresh = owner(lambda: common.place(latest, signs))
            else:
                fresh = self.placed(self.source.team())
            if not fresh or fresh["meta"] != cfg["meta"]:
                raise session_delivery.Changed
            return fresh

        def observe(member, seat):
            if member in cfg["members"].values():
                return self.look(member, seat)

        return chat_wake.ChatWakeIO(
            data=self.source.data, team=current, folder=self.source.folder, program=self.program,
            server=self.server, seats=self.seats, chat_run=chat.run, observe_member=observe,
            observe_lead=self.observe_lead, deliver_member=partial(self.channel.inbox, queued=owner is None),
            deliver_lead=self.lead, remote_team=self.source.team, generation=self.channel.generation,
            probe_server=self.server if owner else self.channel.probe("server"), owner=owner or (lambda decide: decide()))

    def schedule(self, cfg, seat, now):
        panes = cfg["meta"].get("lead_panes", {})
        keys = set().union(*(async_dispatch.targets(cfg, who, pane) for who, pane in panes.items()))
        if keys:
            def leads_finished(result):
                if lead := result.result():
                    self.busy.update((lead,) if isinstance(lead, str) else panes)
                self.schedule_chat(cfg, seat, now, members=False)

            def deliver_lead(owner):
                def fenced(decide):
                    owns = transaction(self.source.data, owner, lambda db: embedded_runtime.owns(db, self.channel.generation))
                    if not owns:
                        raise session_delivery.Changed
                    return owner(decide)

                return self.lead_step(cfg, seat, now, owner=fenced)

            self.worker.submit(keys, deliver_lead, leads_finished)
        self.schedule_chat(cfg, seat, now, members=True)

    def schedule_chat(self, cfg, seat, now, *, members, only=None):
        blocked = self.busy if members else self.busy | set(cfg["members"])
        if only is not None:
            blocked = blocked | (cfg["members"].keys() - {only})
        pin, due = chat_wake.recipients(self.io(cfg), cfg, now, blocked, leads=not members)
        for who, is_lead in due:
            self.submit_chat(cfg, seat, now, pin, who, is_lead)

    def submit_chat(self, cfg, seat, now, pin, who, is_lead):
        pane = cfg["meta"]["lead_panes"].get(who) if is_lead else cfg["members"][who].get("pane")

        def deliver(owner):
            if not (not is_lead and remote_members.owner(cfg.get("remotes", {}), who)):
                if not pin or self.server(cfg) != pin:
                    return
            io = self.io(cfg, owner)
            looks = {who: self.observe_lead(cfg, who, pane, seat, pin)} if is_lead else {}
            claimed = owner(lambda: chat_wake.claims(io, cfg, time_now(), pin, [(who, is_lead)], looks))
            if claimed:
                chat_wake.attempt(io, cfg, seat, pin, claimed[0], time_now())

        self.worker.submit(async_dispatch.targets(cfg, who, pane), deliver, lambda result: result.result())

    def program(self):
        return os.path.abspath(self.source.program())

    def lead(self, cfg, who, seen, line, ready):
        try:
            if not ready():
                return "blocked"
            agent = seen["agent"]
            if not profile(agent).external:
                result = session_delivery.inbox(self.deliver_line, cfg, seen["pane"], {**seen, "session": seen["pin"][-1]},
                                                line, ready, agent)
                return "sent" if result is True else "blocked" if isinstance(result, str) else "uncertain"
            result = lead_input.send(agent, line, who, "inbox", seen.get("context_left"),
                                     self.program(), self.source.folder())
            return result if result in ("sent", "blocked") else "uncertain"
        except Exception:
            return "uncertain"
