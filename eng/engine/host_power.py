"""Own an idle-sleep inhibitor and report unusually late rounds."""
from collections import deque
import os
import shutil
import subprocess
import sys
import time

from domain.notice import notice
from store.state import read
from .supervisor import stop_child


def inhibitor_command():
    if sys.platform == "darwin":
        helper = shutil.which("caffeinate")
        return ([helper, "-i", "-w", str(os.getpid())], subprocess.DEVNULL) if helper else None
    if sys.platform.startswith("linux") and (helper := shutil.which("systemd-inhibit")):
        # EOF releases the Linux helper even if the engine dies without cleanup.
        return ([helper, "--what=idle", "--mode=block", "--no-ask-password", "--who=AEM", "--why=Active team work",
                 sys.executable, "-c", "import sys; sys.stdin.buffer.read(1)"], subprocess.PIPE)
    return None


class Inhibitor:
    def __init__(self, log):
        self.log = log
        self.child = None
        self.retry_at = 0
        self.warned = False

    def sync(self, required, now):
        if not required:
            self.close()
            self.retry_at, self.warned = 0, False
            return
        if self.child:
            if self.child.poll() is None:
                return
            self.close()
            self.warn("Idle sleep inhibitor exited")
        if now < self.retry_at:
            return
        self.retry_at = now + 60
        command = inhibitor_command()
        if not command:
            self.warn("Idle sleep inhibitor unavailable")
            return
        argv, stdin = command
        try:
            self.child = subprocess.Popen(argv, stdin=stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self.warn("Could not start the idle sleep inhibitor")

    def warn(self, message):
        if not self.warned:
            self.warned = True
            self.log(message)

    def close(self):
        child, self.child = self.child, None
        if child is None:
            return
        if child.stdin is not None:
            child.stdin.close()
            try:
                child.wait(0.25)
                return
            except subprocess.TimeoutExpired:
                pass
        stop_child(child, 1)


class RoundClock:
    def __init__(self, every):
        self.every = every
        self.previous = None
        self.pending = deque()

    def observe(self, wall, mono):
        previous, self.previous = self.previous, (wall, mono)
        if previous is None:
            return
        wall_elapsed, elapsed = wall - previous[0], mono - previous[1]
        if max(wall_elapsed, elapsed) > max(60, 3 * self.every):
            possible_sleep = wall_elapsed - elapsed >= max(15, self.every)
            self.pending.append((previous[0], wall, max(wall_elapsed, elapsed), possible_sleep))

    def report(self, report_gap):
        while self.pending:
            report_gap(*self.pending[0])
            self.pending.popleft()


def record_gap(data, keep, /, before, now, elapsed, possible_sleep):
    start, end = (time.strftime("%m-%d %H:%M:%S %Z", time.localtime(t)) for t in (before, now))
    detail = " (possible host sleep or wall-clock change)" if possible_sleep else ""
    text = f"Loop round delayed by a {elapsed:.0f}s gap from {start} to {end}{detail}."
    with data() as db:
        if read(db, "mode") == "live":
            keep(db, [notice("LATER", f"engine gap {before} {now}", None, None, text, "lead")], now)
