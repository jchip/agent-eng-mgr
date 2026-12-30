"""Keep the team engine independent of its dashboard and terminal."""
import fcntl
import json
import os
import select
import signal
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from domain.errors import No


@dataclass(frozen=True)
class Timing:
    stall: float = 45
    poll: float = 1
    grace: float = 3
    retry: float = 1
    max_retry: float = 8


def team_lock(folder):
    """Own the existing lock throughout startup, work, and engine replacement."""
    lock = open(Path(folder, "loop.lock"), "a+b", buffering=0)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock.truncate(0)
    except BaseException as e:
        lock.close()
        if isinstance(e, BlockingIOError):
            raise No("the loop of this team runs already") from None
        raise
    return lock


def same_lock(folder, fd):
    try:
        return os.path.samestat(os.fstat(fd), os.stat(Path(folder, "loop.lock")))
    except FileNotFoundError:
        return False


def request_stop(folder):
    """Address the run holding this lock without relying on a saved process ID."""
    try:
        lock = os.fdopen(os.open(Path(folder, "loop.lock"), os.O_RDWR | os.O_APPEND), "r+b", buffering=0)
    except FileNotFoundError:
        return "the loop of this team is not running"
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            owner = lock.readline(64).split()
            if len(owner) != 2 or owner[0] != b"supervisor":
                raise No("the loop is starting or running without a supervisor") from None
            lock.write(b"stop " + owner[1] + b"\n")
            return "loop stop requested"
    return "the loop of this team is not running"


@contextmanager
def stopping():
    asked = None

    def ask(signum, _frame):
        nonlocal asked
        asked = signum

    old = {sig: signal.signal(sig, ask) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield lambda: asked
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def stop_child(child, grace):
    """Signal only the direct child we started, then reap it before replacement."""
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(grace)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def run(folder, program, beside, timing=Timing()):
    """Run beside a detached supervisor and return the caller's stop signal, if any."""
    token = uuid.uuid4().hex
    with stopping() as asked:
        with team_lock(folder) as lock, open(Path(folder, "loop.log"), "ab") as log:
            lock.write(f"supervisor {token}\n".encode("ascii"))
            fd = lock.fileno()
            child = subprocess.Popen([sys.executable, program, "_supervisor", folder, str(fd), token,
                                      json.dumps(asdict(timing))], pass_fds=(fd,), start_new_session=True,
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        with beside():
            while not asked():
                try:
                    if child.wait(timing.poll):
                        raise No("the loop supervisor failed. See loop.log")
                    return
                except subprocess.TimeoutExpired:
                    pass
            # The supervisor gives its own engine time to exit before escalating.
            stop_child(child, timing.grace + 2 * timing.poll + 1)
        return asked()


def supervise(folder, program, fd, token, timing):
    """The sole owner of engine recovery, even after the terminal disappears."""
    stop_line = f"stop {token}".encode("ascii")
    with os.fdopen(fd, "rb") as lock, stopping() as asked:
        def stopped():
            return (asked() or (os.path.isdir(folder) and not same_lock(folder, fd))
                    or stop_line in os.pread(fd, os.fstat(fd).st_size, 0).splitlines())

        pending, delay = None, timing.retry
        while not stopped():
            started = time.monotonic()
            reason, delivered = start_engine(folder, program, lock.fileno(), pending, stopped, timing)
            if reason is None or stopped():
                break
            # Keep the same notice key until a replacement confirms its commit.
            if pending is None or delivered:
                pending = (uuid.uuid4().hex, reason)
            if time.monotonic() - started >= 60:
                delay = timing.retry
            deadline = time.monotonic() + delay
            while not stopped() and time.monotonic() < deadline:
                time.sleep(min(timing.poll, max(0, deadline - time.monotonic())))
            delay = min(timing.max_retry, delay * 2)


def start_engine(folder, program, lock_fd, recovery, stopped, timing):
    read_fd, write_fd = os.pipe()
    try:
        try:
            child = subprocess.Popen([sys.executable, program, "_engine", folder, str(lock_fd), str(write_fd),
                                      json.dumps(recovery)], pass_fds=(lock_fd, write_fd))
        except OSError as e:
            print(f"Could not start the engine ({e})", file=sys.stderr, flush=True)
            return "engine startup failed", False
        finally:
            os.close(write_fd)
        try:
            return watch(child, read_fd, stopped, timing)
        finally:
            stop_child(child, timing.grace)
    finally:
        os.close(read_fd)


def watch(child, fd, stopped, timing):
    last_beat = last_poll = time.monotonic()
    delivered = False
    while not stopped():
        ready, _, _ = select.select([fd], [], [], timing.poll)
        data = os.read(fd, 4096) if ready else None
        now = time.monotonic()
        if data or now - last_poll > timing.stall:  # allow a suspended supervisor a fresh observation window
            last_beat = now
        if data and b"R" in data:
            delivered = True
        last_poll = now
        code = child.poll()
        if data == b"" and code is None:
            try:
                code = child.wait(timing.poll)
            except subprocess.TimeoutExpired:
                return "engine heartbeat closed", delivered
        if code is not None:
            if code < 0:
                return f"engine was killed by signal {-code}", delivered
            return f"engine exited with status {code}", delivered
        if now - last_beat >= timing.stall:
            return "engine heartbeat stalled", delivered
    return None, delivered
