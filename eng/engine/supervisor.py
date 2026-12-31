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

from agents.terminal_windows import supervisor_pid
from domain.errors import No


@dataclass(frozen=True)
class Timing:
    stall: float = 45
    poll: float = 1
    grace: float = 3
    retry: float = 1
    max_retry: float = 8
    wait: float = 15    # a new start waits so long for a loop that was told to stop


def owner(lock):
    """The token of the supervisor that wrote this lock, and whether it was told to stop."""
    lines = os.pread(lock.fileno(), 4096, 0).splitlines()
    first = lines[0].split() if lines else []
    token = first[1] if len(first) == 2 and first[0] == b"supervisor" else None
    return token, token is not None and b"stop " + token in lines


def team_lock(folder, wait=Timing.wait):
    """Own the existing lock throughout startup, work, and engine replacement."""
    lock = open(Path(folder, "loop.lock"), "a+b", buffering=0)
    try:
        began = None
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                began = began or time.monotonic()
                stopping = owner(lock)[1]
                # A status check holds the lock for a moment, so one refusal isn't a running loop yet.
                if time.monotonic() - began >= (wait if stopping else min(wait, .3)):
                    raise No(f"the old loop is still stopping after {wait:g}s" if stopping else
                             "the loop of this team runs already") from None
            time.sleep(.05)
        lock.truncate(0)
    except BaseException:
        lock.close()
        raise
    return lock


def settle(folder, wait=Timing.wait):
    """Wait until a loop that was told to stop has ended. Any other loop is left alone."""
    deadline = time.monotonic() + wait
    while observe(folder, identify=False)["state"] == "stopping":
        if time.monotonic() >= deadline:
            raise No(f"the old loop is still stopping after {wait:g}s")
        time.sleep(.05)


def observe(folder, *, identify=True):
    """The process that holds the lock now, never a saved ID or the time of a round."""
    try:
        lock = open(Path(folder, "loop.lock"), "rb")
    except FileNotFoundError:
        return {"state": "stopped"}
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return {"state": "stopped"}
        except BlockingIOError:
            token, stopping = owner(lock)
    state = "stopping" if stopping else "running"
    if not identify:
        return {"state": state}
    try:
        pid = token and supervisor_pid(token.decode("ascii", "replace"))
    except (OSError, subprocess.SubprocessError):
        pid = None
    return {"state": state, "pid": int(pid)} if pid else {"state": "unverified"}


def failed(folder, reason):
    """Keep why the loop failed for status, and add it to loop.log."""
    at, reason = time.time(), " ".join(str(reason).split())[:300]
    try:
        with open(Path(folder, "loop.log"), "a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%m-%d %H:%M:%S', time.localtime(at))} LOOP FAILED {reason}\n")
        new = Path(folder, f"loop.failed.{os.getpid()}")
        new.write_text(json.dumps({"at": at, "reason": reason}), encoding="utf-8")
        os.replace(new, Path(folder, "loop.failed"))
    except OSError:
        pass  # the caller still reports the failure itself


def failure(folder, since=0):
    """The last failure after this time, such as the last round."""
    try:
        last = json.loads(Path(folder, "loop.failed").read_text(encoding="utf-8"))
        return last if last["at"] > since else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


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
    lock = team_lock(folder, timing.wait)  # before the signal handlers, so Ctrl-C ends the wait
    with stopping() as asked:
        with lock, open(Path(folder, "loop.log"), "ab") as log:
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
            told = stop_line in os.pread(fd, os.fstat(fd).st_size, 0).splitlines()
            if asked() and not told:
                os.write(fd, stop_line + b"\n")  # a new start sees that this loop is ending
            return told or asked() or (os.path.isdir(folder) and not same_lock(folder, fd))

        pending, delay = None, timing.retry
        while not stopped():
            started, began = time.monotonic(), time.time()
            reason, delivered = start_engine(folder, program, lock.fileno(), pending, stopped, timing)
            if reason is None or stopped():
                break
            if not failure(folder, began):  # the engine may have said more itself
                failed(folder, reason)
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
