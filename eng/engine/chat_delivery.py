"""Run inbox wakes after the ordinary round's actions and lead wake."""
from dataclasses import dataclass, field
import os
from typing import Callable

from agents import lead_input, session_delivery
from domain.assistants import profile
from . import chat, chat_wake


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

    def dispatch(self, seen, plan):
        # Include attempted actions even when their input could not be confirmed.
        self.busy.update(plan.restarted)
        self.busy.update(n["member"] for n in plan.actions if n["types"])
        return self.dispatcher.dispatch(seen, plan)

    def wake(self, cfg, seat, now):
        if lead := self.lead_step(cfg, seat, now):
            self.busy.update((lead,) if isinstance(lead, str) else cfg["meta"]["lead"])

        def current():
            fresh = self.placed(self.source.team())
            if fresh["meta"] != cfg["meta"]:
                raise session_delivery.Changed
            return fresh

        def observe(member, seat):
            if member not in cfg["members"].values():
                return None  # A command or pane changed since dispatch.
            return self.look(member, seat)

        io = chat_wake.ChatWakeIO(
            data=self.source.data, team=current, folder=self.source.folder, program=self.program,
            server=self.server, seats=self.seats, chat_run=chat.run, observe_member=observe,
            observe_lead=self.observe_lead, deliver_member=self.channel.inbox, deliver_lead=self.lead, remote_team=self.source.team,
            generation=self.channel.generation, probe_server=self.channel.probe("server"))
        try:
            return chat_wake.step(io, cfg, seat, now, busy_members=self.busy)
        except Exception:
            # A failed inbox read must not abort the round or expose chat or sender text.
            return []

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
