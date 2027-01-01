"""Reconnect with the same backoff and foreground stop control for either transport."""
from contextvars import ContextVar
import sys
from threading import Event
import time

WAITS = (1, 2, 5, 10, 30, 60)
current = ContextVar("connector", default=None)


class Stopped(Exception):
    """The operator closed the dashboard."""


class Control:
    """Only the connector worker sees this control. Other transports keep their normal waits and diagnostics."""
    def __init__(self):
        self.stop = Event()
        self.note = None

    def run(self, serve):
        token = current.set(self)
        try:
            check()
            serve()
        except Stopped:
            pass
        finally:
            current.reset(token)


def check(delay=0):
    """A cancellation point, optionally sleeping until the next local reading."""
    control = current.get()
    if control:
        if control.stop.is_set() or (delay and control.stop.wait(delay)):
            raise Stopped
    elif delay:
        time.sleep(delay)


def retry(name, attempt, wait):
    failures = 0
    while True:
        check()
        welcomed, why = attempt()
        failures = 0 if welcomed else failures + 1
        pause = WAITS[min(failures, len(WAITS) - 1)]
        if control := current.get():
            control.note = f"Next try in {pause} s · {why[:200]}"
        else:
            print(f"{time.strftime('%H:%M:%S')} {name}: {why}. Next try in {pause} s", file=sys.stderr, flush=True)
        wait(pause)
        if control:
            control.note = None
