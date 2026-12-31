"""Processes that belong to a private tmux server by descent. Nothing is searched by name, and no table is read."""
import ctypes
import json
import os
from pathlib import Path
import signal
import sys
import time

FAKE = str(Path(__file__).resolve().with_name("fake_member.py"))


def born(pid):
    from agents.claude_probe import process_started
    return process_started(pid)


def _children(pid):
    if sys.platform == "darwin":
        found = (ctypes.c_int * 1024)()
        count = ctypes.CDLL("/usr/lib/libproc.dylib").proc_listchildpids(pid, found, ctypes.sizeof(found))
        return list(found[:max(0, count)])
    try:
        return [int(n) for task in Path(f"/proc/{pid}/task").iterdir() for n in (task / "children").read_text().split()]
    except OSError:
        return []


def _standin(pid, owned):
    """What to call this process if it runs exactly one of the stand-in scripts, or None."""
    from agents.codex_layout import _invocation
    try:
        args = [os.fsdecode(arg) for arg in _invocation(pid)[0]]
    except OSError:
        return None
    if len(args) < 2 or not os.path.basename(args[0]).lower().startswith("python"):
        return None
    if args[1] != FAKE:
        try:
            if os.path.basename(args[1]) != "fixture.py" or owned(args[1]) != args[1]:
                return None
        except ValueError:
            return None
    return " ".join([os.path.basename(args[1]), *args[2:3]])


class Ledger:
    """PID, birth and name of each owned process, in an unnamed file that also outlives a killed watcher."""

    def __init__(self, fd):
        self.fd, self.known = fd, set()

    def add(self, pid, name):
        birth = born(pid)
        if birth and (pid, *birth) not in self.known:
            self.known.add((pid, *birth))
            os.write(self.fd, (json.dumps([pid, birth, name]) + "\n").encode())

    def descend(self, server, owned):
        """Add the stand-ins below our own server. The caller holds it as an unreaped child."""
        todo = _children(server)
        while todo:
            pid = todo.pop()
            birth = born(pid)
            if birth and (pid, *birth) not in self.known and (name := _standin(pid, owned)) and born(pid) == birth:
                self.add(pid, name)
            todo += _children(pid)

    def alive(self):
        rows = os.pread(self.fd, os.fstat(self.fd).st_size, 0).splitlines()
        return [(pid, birth, name) for pid, birth, name in map(json.loads, rows) if born(pid) == birth]

    def end(self, wait=1):
        """End what is still alive after a moment. Returns its names. The birth is checked before each signal."""
        left = self._wait(wait)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for pid, birth, _ in self.alive():
                if born(pid) == birth:
                    os.kill(pid, sig)
            if not self._wait(1):
                break
        return [f"{name} (pid {pid})" for pid, _, name in left]

    def _wait(self, seconds):
        deadline = time.monotonic() + seconds
        while (left := self.alive()) and time.monotonic() < deadline:
            time.sleep(.02)
        return left
