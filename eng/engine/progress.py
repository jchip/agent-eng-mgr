"""Report finished steps of a supervised round."""
from contextlib import contextmanager
from contextvars import ContextVar

_callbacks = ContextVar("progress", default=(None, None, None))


@contextmanager
def reporting(callback, pulse=None, *, cancel=None):
    token = _callbacks.set((callback, pulse, cancel))
    try:
        yield
    finally:
        _callbacks.reset(token)


def completed():
    """The engine thread can record a recovery notice outside a transaction."""
    callback = _callbacks.get()[0]
    if callback:
        callback()


def worker_pulse():
    """Capture only the pipe write before starting a worker."""
    return _callbacks.get()[1]


def worker_cancel():
    """The stop event is scoped to the read-only observation."""
    return _callbacks.get()[2]
