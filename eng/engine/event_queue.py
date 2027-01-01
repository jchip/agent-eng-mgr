"""A small queue of replaceable monotonic deadlines and timed-work probes."""
from concurrent.futures import FIRST_COMPLETED, Future, wait
import os
import time
from pathlib import Path

from store.timed_watch import TimedWatch


PROBE_EVERY = 1


class EventQueue:
    def __init__(self):
        self.deadlines = {}

    def set(self, event, at):
        if at is None:
            self.deadlines.pop(event, None)
        else:
            self.deadlines[event] = at

    def sooner(self, event, at):
        self.set(event, min(at, self.deadlines.get(event, at)))

    def wait(self, **completions):
        sources = {name: {items} if isinstance(items, Future) else set(items)
                   for name, items in completions.items() if items is not None}
        futures = set().union(*sources.values())
        event = min(self.deadlines, key=self.deadlines.get)
        while (delay := self.deadlines[event] - time.monotonic()) > 0:
            if not futures:
                time.sleep(delay)
                continue
            done = wait(futures, timeout=delay, return_when=FIRST_COMPLETED).done
            if done and time.monotonic() < self.deadlines[event]:
                return next(name for name, items in sources.items() if items & done)
        del self.deadlines[event]
        return event


def revision(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


class TimedEvents:
    def __init__(self, folder, team, check_ttl):
        self.folder, self.team = Path(folder), team
        self.watch = TimedWatch(folder, check_ttl)
        self.settings = self.machines = self.machine_path = self.cfg = None
        self.last_attempt = None
        self.retry_after = 0

    def close(self):
        self.watch.close()

    def resources_changed(self):
        settings = revision(self.folder / "team.json")
        changed = settings != self.settings or self.machine_path is None
        if changed:
            self.cfg = self.team()
            self.machine_path = self.folder / os.path.expanduser(self.cfg.get("machines_db") or "machines.db")
            self.settings = settings
        current = (revision(self.machine_path), revision(self.machine_path.with_name(self.machine_path.name + "-wal")))
        changed = changed or current != self.machines
        self.machines = current
        return changed

    def probe(self, queue, runner, mono, wall):
        changed = self.watch.refresh()
        changed = self.resources_changed() or changed
        plan = self.watch.plan
        last = self.last_attempt
        waiting = plan.waiting if changed or last is None or wall < last else tuple(t for t in plan.waiting if t > last)
        expiry = tuple(t for t in plan.expiry if (last is None or t > last)) if plan.waiting else ()
        active = list(plan.active)
        for at, no, path in plan.monitors:
            if at <= wall and runner.scan_blocked(no, path):
                active.remove(at)       # its read wakes the scheduler
        due = min((*active, *waiting, *expiry), default=None)
        if runner.jobs_ready(plan.jobs) or runner.watch_ready(plan.watched, self.cfg, wall):
            due = wall
        queue.set("timed", None if due is None else max(self.retry_after, mono + max(0, due - wall)))
        return plan.keep_awake
