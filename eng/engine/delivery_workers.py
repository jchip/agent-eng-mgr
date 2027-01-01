"""Bounded delivery work and owner callbacks for the continuous scheduler."""
from collections import deque
from concurrent.futures import Future
from queue import SimpleQueue
from threading import Event, Lock, Thread
from time import monotonic

from .progress import reporting


class DeliveryWorkers:
    def __init__(self, limit=4):
        self.limit = limit
        self.targets = {}
        self.backlog = deque()
        self.messages = SimpleQueue()
        self.lock = Lock()
        self.ready = Future()
        self.closed = Event()
        self.waiting = set()
        self.recovered = False
        self.member_offset = 0

    def active(self):
        return bool(self.targets)

    def wait(self, queue, observation, scans):
        return queue.wait(observed=observation, delivery=self.ready if self.active() else None, scanned=scans)

    def observation_pulse(self, pulse):
        if pulse and not self.active():
            pulse()

    def submit(self, targets, work, finish):
        targets = set(targets)
        if targets.intersection(self.targets) or any(targets.intersection(job[0]) for job in self.backlog):
            return False
        if len(set(self.targets.values())) < self.limit:
            self.start(targets, work, finish)
        elif len(self.backlog) < self.limit:
            self.backlog.append((targets, work, finish))
        else:
            return False
        return True

    def start(self, targets, work, finish):
        def run():
            result = Future()
            try:
                with reporting(None, cancel=self.closed):
                    result.set_result(work(self.call))
            except BaseException as error:
                result.set_exception(error)
            self.post(lambda: self.finish(targets, finish, result), finished=True)

        worker = Thread(target=run, name="round-delivery", daemon=True)
        self.targets.update(dict.fromkeys(targets, worker))
        worker.start()

    def finish(self, targets, finish, result):
        for target in targets:
            self.targets.pop(target)
        if self.backlog:
            self.start(*self.backlog.popleft())
        finish(result)

    def post(self, callback, *, finished=False):
        with self.lock:
            if self.closed.is_set():
                return False
            self.messages.put((callback, finished))
            if not self.ready.done():
                self.ready.set_result(None)
        return True

    def call(self, decide):
        """Ask the scheduler to run a short policy or store operation."""
        result = Future()

        def run():
            try:
                result.set_result(decide())
            except Exception as error:
                result.set_exception(error)

        with self.lock:
            if self.closed.is_set():
                raise InterruptedError("delivery worker stopped")
            self.waiting.add(result)
            self.messages.put((run, False))
            if not self.ready.done():
                self.ready.set_result(None)
        try:
            return result.result()
        finally:
            with self.lock:
                self.waiting.discard(result)

    def step(self):
        with self.lock:
            callback, finished = self.messages.get_nowait()
            if self.messages.empty():
                self.ready = Future()
        callback()
        return finished

    def close(self):
        with self.lock:
            self.closed.set()
            self.backlog.clear()
            for request in self.waiting:
                if not request.done():
                    request.set_exception(InterruptedError("delivery worker stopped"))
        deadline = monotonic() + 1
        for worker in set(self.targets.values()):
            worker.join(max(0, deadline - monotonic()))


def inline(decide):
    return decide()


def transaction(data, owner, decide):
    def apply():
        with data() as db:
            return decide(db)

    return owner(apply)
