"""Register a fixture's detached processes before they can run, even if the runner dies during launch."""
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path[:0] = [str(HERE), str(HERE.parent / "eng")]

from private_processes import born


def register(root):
    """The watcher closes admission by renaming the directory. A late child must fail before running."""
    kind, team = sys.argv[1:3]
    pid = os.getpid()
    birth = born(pid)
    if not birth or Path(team).resolve() != root.parent:
        raise RuntimeError("cannot verify private supervisor launch")
    record = root / "pending" / str(pid)
    record.write_text(json.dumps([kind, team, pid, birth]))
    record.rename(root / "open" / str(pid))


def alive(records):
    from agents.codex_layout import _invocation
    for kind, team, pid, birth in records:
        if not birth or born(pid) != birth:
            continue
        try:
            args = _invocation(pid)[0]
        except OSError:
            continue
        if args[2:4] == [os.fsencode(kind), os.fsencode(team)] and born(pid) == birth:
            yield kind, pid


def records(folder):
    for path in folder.iterdir():
        kind, team, pid, birth = json.loads(path.read_text())
        if (kind in ("_supervisor", "_engine") and Path(team).resolve() == folder.parent.parent
                and path.name == str(pid) and pid > 1):
            yield kind, team, pid, birth


def watch(root):
    normal = sys.stdin.readline() == "close\n"
    closed = root / "closed"
    (root / "open").rename(closed)
    owned = list(records(closed))
    # A normal stop can release the lock just before process exit.
    end = time.monotonic() + (1 if normal else 0)
    while (left := list(alive(owned))) and time.monotonic() < end:
        time.sleep(.02)
    if not left:
        return
    # TERM asks the verified supervisor to stop its engine. The team lock might have a new owner.
    for target, sig in (("_supervisor", signal.SIGTERM), ("_engine", signal.SIGTERM),
                        ("_engine", signal.SIGKILL), ("_supervisor", signal.SIGKILL)):
        for kind, pid in alive(owned):
            if kind != target:
                continue
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        end = time.monotonic() + 1
        while any(alive(owned)) and time.monotonic() < end:
            time.sleep(.02)
    if any(alive(owned)):
        sys.exit(f"private processes still alive: {left}")
    if normal:
        sys.exit(f"left running and had to be stopped: {left}")


class PrivateSupervisor:
    """Only children launched with this private Python path install the startup check."""

    def __init__(self, team):
        from private_tmux import _owned
        _owned(Path(team, "loop.lock"))
        self.root = Path(tempfile.mkdtemp(dir=team)).resolve()
        (self.root / "open").mkdir()
        (self.root / "pending").mkdir()
        (self.root / "sitecustomize.py").write_text(f"""import sys
if len(sys.argv) == 6 and sys.argv[1] in ("_supervisor", "_engine"):
    try:
        from pathlib import Path
        sys.path.insert(0, {str(HERE)!r})
        from private_supervisor import register
        sys.path.pop(0)
        register(Path(__file__).parent)
    except Exception as error:
        raise SystemExit(f"private launch failed: {{error}}")
""")
        self.path = os.pathsep.join((str(self.root), str(HERE.parent / "eng")))
        self._watch = subprocess.Popen([sys.executable, "-I", __file__, self.root], start_new_session=True,
                                       stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def running(self):
        return dict(alive(records(self.root / "open")))

    def env(self):
        return dict(os.environ, PYTHONPATH=self.path)

    def wrap_tmux(self, path, launcher):
        # The private tmux launcher passes this environment to the new server and its panes.
        path.write_text(f'#!/bin/sh\nPYTHONPATH={shlex.quote(self.path)} exec {shlex.quote(str(launcher))} "$@"\n')
        path.chmod(0o700)

    def close(self):
        if self._watch.stdin.closed:
            return
        _, error = self._watch.communicate("close\n", timeout=10)
        if self._watch.returncode:
            raise RuntimeError(error.strip() or "private supervisor watcher failed")


if __name__ == "__main__":
    watch(Path(sys.argv[1]))
