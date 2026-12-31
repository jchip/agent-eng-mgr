"""Use with PrivateTmux() as server, or register server.close with addCleanup immediately."""
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time


def _client(path, *args):
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    return subprocess.run(["tmux", "-N", "-S", path, "--", *args], stdin=subprocess.DEVNULL,
                          env=env, capture_output=True, text=True, timeout=2)


def _identity(path):
    info = os.lstat(path)
    if not stat.S_ISSOCK(info.st_mode):
        raise RuntimeError("socket replaced")
    return [info.st_dev, info.st_ino]


class PrivateTmux:
    """An empty foreground server on a fresh socket. Use run("new-session", "-d", ...).
    The watcher owns the child for at most five minutes. run() never starts another server.
    """

    def __init__(self, *, seconds=300):
        if not 0 < seconds <= 300:
            raise ValueError("expected a lifetime of up to 300 seconds")
        args = [sys.executable, "-I", os.path.abspath(__file__), str(os.getpid()), str(seconds)]
        self._watch = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True, text=True)
        try:
            if not select.select([self._watch.stdout], [], [], 6)[0]:
                raise RuntimeError("private tmux startup timed out")
            ready = self._watch.stdout.readline()
            if not ready:
                raise RuntimeError("private tmux failed to start")
            self.socket, self.pid, self.started, self._file = json.loads(ready)
        except BaseException:
            self.close()
            raise

    def run(self, *args):
        if self._watch.poll() is not None or _identity(self.socket) != self._file:
            raise RuntimeError("private tmux socket changed")
        result = _client(self.socket, *args)
        result.check_returncode()
        return result.stdout

    def close(self):
        # Closing the pipe asks the watcher to stop, even if startup failed.
        _, error = self._watch.communicate(timeout=10)
        if self._watch.returncode:
            raise RuntimeError(error.strip() or "private tmux watcher failed")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _ready(child, path):
    deadline = time.monotonic() + 3
    while child.poll() is None and time.monotonic() < deadline:
        if os.path.lexists(path):
            file = _identity(path)
            result = _client(path, "display-message", "-p", "#{pid} #{start_time}")
            if not result.returncode:
                pid, started = map(int, result.stdout.split())
                if pid != child.pid or child.poll() is not None or _identity(path) != file:
                    raise RuntimeError("wrong private tmux server")
                return started, file
        time.sleep(.02)
    raise RuntimeError("private tmux did not start")


def _stop(child, path, started, file):
    if child.poll() is not None:
        return
    try:
        if _identity(path) != file:
            raise RuntimeError("socket replaced")
        # Check inside tmux as well, in case the socket changed after lstat.
        guard = f"#{{&&:#{{==:#{{pid}},{child.pid}}},#{{==:#{{start_time}},{started}}}}}"
        result = _client(path, "if-shell", "-F", guard, "kill-server", "display-message -p refused")
        if result.returncode or result.stdout.strip():
            raise RuntimeError((result.stderr or result.stdout).strip() or "command failed")
        if status := child.wait(timeout=1):
            raise RuntimeError(f"server exited {status}")
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"private tmux {child.pid} kill-server failed: {error}") from error


def _watch(owner, seconds):
    os.environ.pop("TMUX", None)
    os.environ.pop("TMUX_PANE", None)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    path = Path(tempfile.mkdtemp(), "socket")
    file = None
    try:
        with tempfile.TemporaryDirectory() as home:
            os.environ.update(HOME=home, TMUX_TMPDIR=home, ZDOTDIR=home, XDG_CONFIG_HOME=home)
            # -D keeps the actual server our unreaped child. Its PID cannot be recycled before wait.
            child = subprocess.Popen(["tmux", "-D", "-f", os.devnull, "-S", path],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                started, file = _ready(child, path)
                print(json.dumps([str(path), child.pid, started, file]), flush=True)
                deadline = time.monotonic() + seconds
                while os.getppid() == owner:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise RuntimeError("private tmux fixture timed out")
                    if select.select([sys.stdin], [], [], min(left, 1))[0]:
                        break
                _stop(child, path, started, file)
            finally:
                _reap(child)
    finally:
        if not os.path.lexists(path):
            path.parent.rmdir()
        elif file and not path.is_symlink() and _identity(path) == file:
            path.unlink()
            path.parent.rmdir()


def _reap(child):
    # The socket may never have appeared or may already be gone. Never signal a recorded PID.
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=2)


if __name__ == "__main__":
    try:
        _watch(int(sys.argv[1]), float(sys.argv[2]))
    except Exception as error:
        sys.exit(str(error))
