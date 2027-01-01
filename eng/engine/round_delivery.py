"""Schedule checked sends and direct typing for a round."""

import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable

from domain.assistants import member
from domain.idle_cache import WAIT_COMPACT
from domain.terminal import endpoint
from store import loop_notices
from store.state import value
from . import idle_rotation
from .progress import completed, worker_pulse
from .remote_hub import binding


@dataclass(frozen=True)
class Gate:
    """Rechecks a member under the lock: after a switch, a move or aem out nothing comes."""
    data: Callable
    team: Callable
    signs: Callable
    placed: Callable

    @contextmanager
    def recheck(self, cfg, who, signs):
        """Yields the database and the team as it is now, or None for the team if this member gets nothing more."""
        with self.data() as db:
            now = self.placed(self.team(), db, signs) if value(db, "mode") == "live" else None
            if now:
                old, current = (team["members"].get(who, {}) for team in (cfg, now))
                if (old.get("pane") != current.get("pane")
                        or binding(now.get("remotes", {}), who) != binding(cfg.get("remotes", {}), who)
                        or old.get("remote", {}).get("epoch") != current.get("remote", {}).get("epoch")):
                    now = None
            yield db, now


@dataclass(frozen=True)
class Dispatcher:
    """Delivers a round's actions: send commands in threads, and at the same time typing into panes."""
    gate: Gate
    uses_send: Callable
    prepare_send: Callable
    run_send: Callable
    act: Callable
    keep: Callable

    def dispatch(self, seen, plan):
        """Returns the notices that were typed."""
        pending = {who: ns for who, ns in by_member(seen.cfg, plan.actions).items() if who not in plan.restarted}
        typed, threads = [], []
        pulse = worker_pulse()

        def send(job):
            try:
                self.run_send(job, seen.now, typed)
            finally:
                if pulse:
                    pulse()

        try:
            for job in SendRoute(self, seen).collect(pending):
                t = threading.Thread(target=send, args=(job,))
                t.start()
                threads.append(t)
            TypeRoute(self, seen, typed).walk(pending)
        finally:
            for t in threads:
                t.join()
        return typed


def by_member(cfg, actions):
    """{member: its actions}. Compacting a wait comes last. For a managed member a stop comes first, then its context rotation."""
    found = {}
    for n in actions:
        if n["types"]:
            found.setdefault(n["member"], []).append(n)
    for who, notices in found.items():
        notices.sort(key=lambda n: n["key"].startswith(WAIT_COMPACT))
        if cfg["members"].get(who, {}).get("manage_context"):
            notices.sort(key=lambda n: (n["types"] != "stop", not n["key"].startswith("hold-stop "),
                                        not n["key"].startswith((idle_rotation.SAVE, idle_rotation.CLEAR))))
    return found


class Route:
    """One way to deliver. A member gets one action; only an undelivered reminder or managed stop lets the next one try."""
    WHILE_OUT = ("save", "clear", "end-wait")

    def __init__(self, dispatcher, seen):
        self.dispatcher, self.seen = dispatcher, seen

    def walk(self, pending):
        for who, notices in pending.items():
            m = self.seen.cfg["members"].get(who, {})
            for n in notices:
                if not self.takes(m, n):
                    continue
                if self.finish(who, m, n) or not (n["key"].startswith("remind ") or (m.get("manage_context") and n["types"] == "stop")):
                    break

    def allows(self, now, who, n):
        return who in now["members"] and (not now["members"][who].get("out") or n["types"] in self.WHILE_OUT)

    def takes(self, m, n):
        """True if this route delivers the action."""
        raise NotImplementedError

    def finish(self, who, m, n):
        """Tries the action. True if the member gets nothing else on this route."""
        raise NotImplementedError


class SendRoute(Route):
    """Prepares jobs for members with a send command. A task goes to one member only."""
    WHILE_OUT = (*Route.WHILE_OUT, "restart")

    def collect(self, pending):
        self.jobs, self.claimed = [], set()
        self.signs = self.dispatcher.gate.signs(self.seen.cfg) if pending else None
        self.walk(pending)
        return self.jobs

    def takes(self, m, n):
        return self.dispatcher.uses_send(m, n["types"]) and not (n["task"] and n["task"] in self.claimed)

    def finish(self, who, m, n):
        d = self.dispatcher
        with d.gate.recheck(self.seen.cfg, who, self.signs) as (db, now):
            if now is None or self._changed(who, m, now):
                return True
            if not self.allows(now, who, n):
                return False
            job, notices = d.prepare_send(db, now, self.seen.states[who], n["key"])
            d.keep(db, notices, self.seen.now)
        if job:
            self.claimed.add(n["task"])
            self.jobs.append(job)
        return bool(job)

    def _changed(self, who, m, now):
        """An external member must be exactly the one that was observed, on the same terminal server."""
        current = now["members"].get(who, {})
        if "remote" in m and "remote" in current:       # its reading may be newer. The delivery compares the session
            m, current = ({k: v for k, v in one.items() if k != "remote"} for one in (m, current))
        return ((member(m).external or member(current).external)
                and (m != current or endpoint(self.seen.cfg) != endpoint(now)))


class TypeRoute(Route):
    """Types into the panes of native members. It holds the lock while it types."""

    def __init__(self, dispatcher, seen, typed):
        super().__init__(dispatcher, seen)
        self.typed = typed

    def takes(self, m, n):
        return "remote" not in m and not member(m).external and not self.dispatcher.uses_send(m, n["types"])

    def finish(self, who, m, n):
        d, seen = self.dispatcher, self.seen
        signs = d.gate.signs(seen.cfg)                  # fresh for each action, and outside the lock
        with d.gate.recheck(seen.cfg, who, signs) as (db, now):
            if now is None or not self.allows(now, who, n):
                return True
            before = loop_notices.typed_at(db, n["key"])
            d.keep(db, d.act(db, now, seen.seat, seen.states[who], n["key"]), seen.now)
            after = loop_notices.typed_at(db, n["key"])
        completed()
        if not before and after:
            self.typed.append(n)
            return True
        return False
