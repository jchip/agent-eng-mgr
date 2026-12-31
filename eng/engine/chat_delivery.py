"""Run inbox wakes after the ordinary round's actions and lead wake."""
from dataclasses import dataclass, field
import os
from typing import Callable

from agents import lead_input, session_delivery
from agents.adapters import adapter
from domain.assistants import member as assistant, profile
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
    invoke_send: Callable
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
            observe_lead=self.observe_lead, deliver_member=self.member, deliver_lead=self.lead, remote_team=self.source.team)
        try:
            return chat_wake.step(io, cfg, seat, now, busy_members=self.busy)
        except Exception:
            # A failed inbox read must not abort the round or expose chat or sender text.
            return []

    def program(self):
        return os.path.abspath(self.source.program())

    def session(self, cfg, pane, seen, line, ready, agent):
        def before_enter():
            if not ready():
                raise session_delivery.Changed

        why = self.deliver_line(cfg, pane, line, before_enter=before_enter, seen=seen, agent=agent)
        if why is None:
            return "sent"
        return "blocked" if why in session_delivery.UNSENT else "uncertain"

    def member(self, cfg, member, pane, seen, line, ready):
        try:
            if not ready():
                return "blocked"
            command = member.get("answer_send") or member.get("send")
            if command:
                ok, _ = self.invoke_send(command, line, retry_busy=True)
                if ok is True:
                    return "sent"
                # Only the guarded exit 2 is distinct from timeout or an unknown failure.
                if ok is None:
                    sender = adapter(member.get("agent")).lead_sender
                    if sender and sender.failure(2, "inbox", seen.get("context_left")) == "blocked":
                        return "blocked"
                return "uncertain"
            if assistant(member).external or member.get("state"):
                return "blocked"
            return self.session(cfg, pane, seen, line, ready, member.get("agent"))
        except Exception:
            return "uncertain"

    def lead(self, cfg, who, seen, line, ready):
        try:
            if not ready():
                return "blocked"
            agent = seen["agent"]
            if not profile(agent).external:
                return self.session(cfg, seen["pane"], {**seen, "session": seen["pin"][-1]}, line, ready, agent)
            result = lead_input.send(agent, line, who, "inbox", seen.get("context_left"),
                                     self.program(), self.source.folder())
            return result if result in ("sent", "blocked") else "uncertain"
        except Exception:
            return "uncertain"
