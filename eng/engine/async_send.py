"""Probe and send on a worker. Authorize and settle on the round owner."""
from contextlib import nullcontext
from dataclasses import dataclass
from functools import partial
import time

from agents.adapters import adapter
from domain.assistants import member as assistant
from domain.terminal import endpoint
from store import loop_notices
from store.state import SERVER_PIN, value
from . import embedded_runtime, remote_members, send, send_claims


@dataclass(frozen=True)
class SendDelivery:
    dispatcher: object
    flow: object
    channel: object
    look: object
    server: object
    invoke: object

    def snapshot(self, who):
        gate = self.dispatcher.gate
        with gate.data() as db:
            cfg = gate.team()
            return cfg, value(db, SERVER_PIN), (value(db, "replaced") or {}).get(who)

    def run(self, owner, seen, notice):
        who = notice["member"]
        cfg, pin, replaced = owner(partial(self.snapshot, who))
        if who not in cfg["members"] or replaced != seen.baseline.replaced.get(who):
            return False
        signs = self.dispatcher.gate.signs(cfg)
        placed = owner(lambda: self.place(cfg, signs))
        if not placed:
            return False
        member = placed["members"][who]
        shown = seen.states[who]
        fresh, bare = self.probe(member)
        if not self.same_session(shown, fresh):
            return False
        current_server = self.server(placed) if member.get("pane") else None
        job = owner(lambda: self.authorize(seen, notice, cfg, placed, pin, replaced, current_server, fresh, bare))
        if not job:
            return False
        if "remote" in job:
            result = remote_members.deliver_job(self.dispatcher.gate.data, self.flow.team, job, owner)
        else:
            result = send.invoke(job, self.flow, self.dispatcher.gate.data, self.invoke)
        owner(lambda: self.finish(job, cfg, replaced, result))
        return True

    def place(self, cfg, signs):
        gate = self.dispatcher.gate
        with gate.data() as db:
            if gate.team() != cfg or value(db, "mode") != "live":
                return None
            return gate.placed(cfg, db, signs)

    def probe(self, member):
        if "remote" in member:
            return member["remote"], None
        fresh = self.look(member, None) or {}
        native = not assistant(member).external or not member.get("pane")
        if native or not member.get("state"):
            return fresh, fresh
        return fresh, self.look({"agent": member["agent"], "pane": member["pane"]}, None) or {}

    @staticmethod
    def same_session(before, after):
        fields = ("session", "pin", "_continuation")
        return all(before.get(k) == after.get(k) for k in fields)

    def authorize(self, seen, notice, cfg, placed, pin, replaced, server, fresh, bare):
        d = self.dispatcher
        who = notice["member"]
        old, member = seen.cfg["members"][who], placed["members"][who]
        remote = member.get("remote")
        exact = member == old if remote is None else remote.get("epoch") == old.get("remote", {}).get("epoch")
        if not exact or endpoint(seen.cfg) != endpoint(placed) or (member.get("pane") and server != pin):
            return None
        state = {**seen.states[who], **{k: v for k, v in fresh.items() if v is not None}}
        with d.gate.data() as db:
            if not self.current(db, cfg, who, replaced) or value(db, SERVER_PIN) != pin:
                return None
            if notice["types"] not in ("save", "clear", "end-wait", "restart") and member.get("out"):
                return None
            n = loop_notices.by_key(db, notice["key"])
            if not n:
                return None
            job, notices = d.prepare_send(db, placed, state, notice["key"])
            d.keep(db, notices, time.time())
            merge = adapter(member.get("agent")).merge_state
            idle = (merge(fresh, bare) if merge and bare is not None else fresh).get("state") == "idle"
            if job and send.authorize(job, self.flow, lambda: nullcontext(db), lambda _: placed, lambda *_: idle,
                                      lambda *_: fresh, lambda *_: bare or fresh):
                if send_claims.arm(db, job["notice"], self.channel.generation):
                    return job
        return None

    def current(self, db, cfg, who, replaced):
        return (embedded_runtime.owns(db, self.channel.generation) and value(db, "mode") == "live"
                and (value(db, "replaced") or {}).get(who) == replaced
                and self.flow.team() == cfg)

    def finish(self, job, cfg, replaced, result):
        with self.dispatcher.gate.data() as db:
            now = time.time()
            if not self.current(db, cfg, job["who"], replaced):
                send_claims.uncertain(db, job["notice"], self.dispatcher.keep, now)
            elif send_claims.release(db, job["notice"], self.channel.generation):
                send.finish(db, job, result, now, None, self.flow, self.dispatcher.keep, armed=True)
