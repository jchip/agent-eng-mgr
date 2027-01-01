"""Bounded threads for monitor log reads. They only read. The scheduler claims and writes."""
from concurrent.futures import Future
import os
from threading import Thread

LIMIT, PER_FOLDER = 8, 4        # a stalled read can't be stopped, so one folder never takes every slot


def _run(reply, read):
    try:
        reply.set_result(read())
    except BaseException as error:
        reply.set_exception(error)


class LogScans:
    def __init__(self):
        self.entries = {}       # monitor: (folder, version, start time, future)
        self.unseen = set()     # futures that have not woken the scheduler

    def blocked(self, no, path):
        """Whether nothing can be done for this monitor now: its read is out, or no slot is free."""
        if entry := self.entries.get(no):
            return not entry[3].done()
        busy = [folder for folder, _, _, reply in self.entries.values() if not reply.done()]
        return len(busy) >= LIMIT or busy.count(os.path.dirname(path)) >= PER_FOLDER

    def poll(self, no, version, path, now, read):
        """(start time, result) of a finished read of this version, else None. Starts a read when it can."""
        if entry := self.entries.get(no):
            if not entry[3].done():
                return None
            if entry[1] == version:
                if entry[3].exception():
                    del self.entries[no]
                return entry[2], entry[3].result()
            del self.entries[no]
        if not self.blocked(no, path):
            reply = Future()
            self.entries[no] = os.path.dirname(path), version, now, reply
            self.unseen.add(reply)
            Thread(target=_run, args=(reply, read), name="log-scan", daemon=True).start()
        return None

    def drop(self, no):
        self.entries.pop(no, None)

    def acknowledge(self):
        """Consume wakeups for the reads that have completed."""
        self.unseen = {reply for reply in self.unseen if not reply.done()}

    def keep(self, due):
        """Forget finished reads of monitors that are no longer due."""
        for no in [no for no, entry in self.entries.items() if no not in due and entry[3].done()]:
            del self.entries[no]
