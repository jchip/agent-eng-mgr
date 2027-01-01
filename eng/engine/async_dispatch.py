"""Admit round actions by member, pane and task in existing notice order."""
from dataclasses import dataclass

from domain.assistants import member as assistant
from domain.terminal import endpoint
from . import async_pane, async_send
from .round_delivery import by_member


def dispatcher(pool, synchronous, channel, flow, pane, look, invoke):
    if pool is None:
        return synchronous
    driver = pane()
    command = async_send.SendDelivery(synchronous, flow(), channel, look, driver.server, invoke)
    return AsyncDispatch(pool, command, async_pane.PaneDelivery(command, driver))


def targets(cfg, who, target, task_ids=()):
    keys = {("member", who)}
    if target:
        keys.add(("pane", endpoint(cfg), target))
    keys.update(("task", task) for task in task_ids if task)
    return keys


@dataclass(frozen=True)
class AsyncDispatch:
    pool: object
    command: object
    native: object

    def dispatch(self, seen, plan, *, followups=None):
        pending = [(who, notices) for who, notices in by_member(seen.cfg, plan.actions).items()
                   if who not in plan.restarted]
        if pending:
            offset = self.pool.member_offset % len(pending)
            self.pool.member_offset += 1
            for who, notices in pending[offset:] + pending[:offset]:
                self.submit(seen, who, notices, (followups or {}).get(who))
        return []

    def submit(self, seen, who, notices, followup=None):
        member = seen.cfg["members"][who]
        keys = targets(seen.cfg, who, member.get("pane"), (n["task"] for n in notices))

        def deliver(owner):
            attempted = False

            def mark_attempted():
                nonlocal attempted
                attempted = True

            for n in notices:
                if self.command.dispatcher.uses_send(member, n["types"]):
                    sent = self.command.run(owner, seen, n)
                elif not assistant(member).external and "remote" not in member:
                    sent = self.native.run(owner, seen, n, on_attempt=mark_attempted if followup else None)
                else:
                    continue
                attempted |= bool(sent)
                if sent or not (n["key"].startswith("remind ") or (member.get("manage_context") and n["types"] == "stop")):
                    break
            return attempted

        def finish(result):
            if not result.result() and followup:
                followup()

        self.pool.submit(keys, deliver, finish)
