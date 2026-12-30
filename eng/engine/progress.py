"""Report finished steps of a supervised round."""
from contextlib import contextmanager
from contextvars import ContextVar

_callbacks = ContextVar("progress", default=(None, None))


@contextmanager
def reporting(callback, pulse=None):
    token = _callbacks.set((callback, pulse))
    try:
        yield
    finally:
        _callbacks.reset(token)


def completed():
    """The engine thread can record a recovery notice outside a transaction."""
    callback, _ = _callbacks.get()
    if callback:
        callback()


def worker_pulse():
    """Capture only the pipe write before starting a send thread."""
    return _callbacks.get()[1]
