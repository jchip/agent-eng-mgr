"""Keep native terminal I/O on its worker and commit authorization on the owner."""
from dataclasses import dataclass, replace
from functools import partial
import time

from agents.session_delivery import UNCERTAIN
from domain.values import ActionKind
from store import loop_notices
from store.state import SERVER_PIN, value
from . import idle_rotation, pane


@dataclass(frozen=True)
class PaneDelivery:
    common: object
    driver: pane.Pane

    def run(self, owner, seen, notice, *, on_attempt=None):
        who = notice["member"]
        cfg, pin, replaced = owner(partial(self.common.snapshot, who))
        if replaced != seen.baseline.replaced.get(who):
            return False
        signs = self.common.dispatcher.gate.signs(cfg)
        placed = owner(lambda: self.common.place(cfg, signs))
        if not placed or placed["members"].get(who) != seen.cfg["members"][who]:
            return False
        member = placed["members"][who]
        if not member.get("pane") or self.driver.server(placed) != pin:
            return False
        fresh = self.driver.look(member, self.driver.seats(placed)) or {}
        driver = replace(self.driver, server=lambda _: pin, seats=lambda _: None, look=lambda *_: fresh,
                         prepare=lambda job: job)
        job = owner(lambda: self.prepare(seen, notice, cfg, placed, pin, replaced, driver))
        if not job:
            return False

        attempt, recorded = None, False

        def commit():
            nonlocal attempt, recorded
            attempt = owner(lambda: self.arm(seen, job, cfg, pin, replaced, driver))
            recorded = True

        def toggle():
            return owner(lambda: self.toggle(job, cfg, pin, replaced))

        n = job.notice
        line = self.common.flow.line(n["types"], who)
        if on_attempt:
            on_attempt()
        try:
            why = pane.deliver_checked(placed, self.driver, n, line, fresh, commit, lambda: pin, toggle,
                                       lifecycle=self.common.channel.lifecycle)
            if not why and not recorded:
                commit()
        except pane.RotationCancelled:
            return False
        owner(lambda: self.finish(job, cfg, pin, replaced, attempt, why))
        return recorded

    def prepare(self, seen, notice, cfg, placed, pin, replaced, driver):
        d = self.common.dispatcher
        with d.gate.data() as db:
            if not self.current(db, cfg, notice, pin, replaced):
                return None
            job = pane.act(db, placed, seen.states[notice["member"]], notice["key"], self.common.flow, driver)
            if isinstance(job, pane.Typing):
                return job
            d.keep(db, job, time.time())
        return None

    def arm(self, seen, job, cfg, pin, replaced, driver):
        n = job.notice
        with self.common.dispatcher.gate.data() as db:
            if not self.current(db, cfg, n, pin, replaced):
                raise pane.RotationCancelled
            confirmed = pane.act(db, job.cfg, seen.states[n["member"]], n["key"], self.common.flow, driver)
            if not isinstance(confirmed, pane.Typing) or confirmed.info != job.info:
                raise pane.RotationCancelled
            if n["key"].startswith((idle_rotation.SAVE, idle_rotation.CLEAR)):
                return pane.claim_rotation(db, job.cfg, {**job.state, **job.fresh}, n, job.info, self.common.flow)
            pane.record_type(db, job, self.common.flow)
        return None

    def toggle(self, job, cfg, pin, replaced):
        with self.common.dispatcher.gate.data() as db:
            return self.current(db, cfg, job.notice, pin, replaced) and loop_notices.claim_transcript_toggle(db, job.notice["id"])

    def current(self, db, cfg, notice, pin, replaced):
        who, what = notice["member"], notice["types"]
        current = loop_notices.by_key(db, notice["key"])
        return (current and self.common.current(db, cfg, who, replaced) and value(db, SERVER_PIN) == pin
                and (not cfg["members"][who].get("out") or what in ("save", "clear", "end-wait")))

    def finish(self, job, cfg, pin, replaced, attempt, why):
        d, flow, n = self.common.dispatcher, self.common.flow, job.notice
        with d.gate.data() as db:
            if not self.current(db, cfg, n, pin, replaced):
                return
            if why == UNCERTAIN or (why and time.time() - n["at"] >= flow.tell):
                d.keep(db, job.trouble(f"can't type: {why}"), time.time())
            elif not why and attempt and n["types"] == ActionKind.SAVE:
                n["typed"] = attempt["at"]
                loop_notices.mark_typed(db, n["id"], n["typed"])
        if n["typed"] and not why:
            flow.log_delivery(n)
