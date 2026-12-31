"""Use with PrivateTmux() as server, or register server.close with addCleanup immediately."""
import contextlib
import getopt
import inspect
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import socket as sockets
import stat
import subprocess
import sys
import tempfile
import time
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / "eng")]
from private_processes import Ledger

PRIVATE = ("HOME", "ZDOTDIR", "XDG_CONFIG_HOME", "TMUX_TMPDIR")
_made = []      # every fixture of this process, for the check at the end of its test module


def _owned(path):
    """Accept only a path in a folder that tempfile made for this user. Never a folder of real servers."""
    path = Path(os.path.abspath(path))
    full = path.parent.resolve() / path.name
    for root in {Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()}:
        if root in full.parents and full != root:
            top = root / full.relative_to(root).parts[0]
            if (re.fullmatch(r"tmp[a-z0-9_]{8}", top.name) and top.is_dir() and (info := top.lstat())
                    and stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077):
                return str(path)
    raise ValueError(f"not in an owned temporary folder: {path}")


def _test():
    """The test that makes the fixture, found on the stack."""
    for frame in inspect.stack():
        test = frame.frame.f_locals.get("self", frame.frame.f_locals.get("cls"))
        kind = test if isinstance(test, type) else type(test)
        if issubclass(kind, unittest.TestCase):
            return kind.__module__, test.id() if kind is not test else f"{kind.__module__}.{kind.__qualname__}"
    return None, "a fixture outside a test"


def _check_after(name):
    """addModuleCleanup needs a tearDownModule on Python 3.9, so the check is one."""
    module = sys.modules[name]
    before = getattr(module, "tearDownModule", None)
    if getattr(before, "checks_tmux", False):
        return

    def after():
        try:
            if before:
                before()
        finally:
            check()

    after.checks_tmux = True
    module.tearDownModule = after


def check():
    """Fail with the name of each test that left a server. Looks only at sockets allocated here."""
    left = []
    while _made:
        server = _made.pop()
        try:
            if not server.closed:
                left.append(f"{server.test} did not close its tmux server at {server.socket}")
                server.close()
            elif pid := server.answers():
                left.append(f"{server.test} left tmux server {pid} at {server.socket}. It has no launch record, so it was not stopped")
            left += [f"{server.test} left {name}" for name in server.ledger.end(wait=0)]
            server._records.close()
        except Exception as error:
            left.append(f"{server.test}: {error}")
    if left:
        raise RuntimeError("; ".join(left))


def _client(path, *args):
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    return subprocess.run(["tmux", "-N", "-S", path, "--", *args], stdin=subprocess.DEVNULL,
                          env=env, capture_output=True, text=True, timeout=2)


def _identity(path):
    info = os.lstat(path)
    if not stat.S_ISSOCK(info.st_mode):
        raise RuntimeError("socket replaced")
    return [info.st_dev, info.st_ino, info.st_mtime_ns]     # a new socket can get the old inode number


class PrivateTmux:
    """An empty foreground server on a fresh socket. Use run("new-session", "-d", ...).
    The watcher owns the child for at most five minutes. run() never starts another server.

    socket: a free path in an owned temporary folder, which stays the caller's. env: values for the server's
    environment, None removes one. config: a tmux file. start=False: the code under test starts the server. Put
    server.bin first on its PATH. The tmux there has the watcher start the server at that moment, as its own child.
    """

    def __init__(self, *, seconds=300, socket=None, env=None, config=None, start=True):
        self.closed, self.socket, self.pid, self._file, self._folder = False, None, None, None, None
        self.module, self.test = _test()
        self.bin = None
        if not 0 < seconds <= 300:
            raise ValueError("expected a lifetime of up to 300 seconds")
        if not start and (socket is None or env or config):
            raise ValueError("a server that other code starts needs a socket, and takes no env or config")
        if socket is not None:
            socket = _owned(socket)
            if os.path.lexists(socket):
                raise ValueError(f"socket exists already: {socket}")
        env = {k: v if v is None else str(v) for k, v in (env or {}).items()}
        for key in PRIVATE:
            if env.get(key) is not None:
                _owned(env[key])
        settings = dict(socket=socket, env=env, config=config and _owned(config), start=start)
        self._records = tempfile.TemporaryFile()
        self.ledger = Ledger(self._records.fileno())
        args = [sys.executable, "-I", os.path.abspath(__file__), str(os.getpid()), str(seconds), str(self.ledger.fd)]
        self._watch = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True, text=True, pass_fds=[self.ledger.fd])
        try:
            self._ask(settings)
            info = os.stat(os.path.dirname(self.socket))
            self._folder = info.st_dev, info.st_ino
        except BaseException:
            self.close()
            raise
        _made.append(self)
        if self.module:
            _check_after(self.module)

    def _ask(self, request):
        try:
            print(json.dumps(request), file=self._watch.stdin, flush=True)
        except BrokenPipeError:
            raise RuntimeError("private tmux watcher ended") from None
        if not select.select([self._watch.stdout], [], [], 8)[0]:
            raise RuntimeError("private tmux startup timed out")
        ready = self._watch.stdout.readline()
        if not ready:
            raise RuntimeError("private tmux failed to start")
        self.socket, self.pid, self.started, self._file, self.bin = json.loads(ready)

    def restart(self):
        """Replace the server on the same path, also after the test itself ended it. The old one is gone first."""
        if self.pid is None:
            raise RuntimeError("the code under test starts this server")
        self._ask("restart")

    def run(self, *args):
        if self._watch.poll() is not None or self._file and _identity(self.socket) != self._file:
            raise RuntimeError("private tmux socket changed")
        result = _client(self.socket, *args)
        result.check_returncode()
        return result.stdout

    def answers(self):
        """The PID of a server on this fixture's own path, even one started after close."""
        try:
            info = os.stat(os.path.dirname(self.socket))
            if (info.st_dev, info.st_ino) == self._folder:
                return _look(self.socket)[0]
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass
        return None

    def close(self):
        if self.closed:
            return
        # Closing the pipe asks the watcher to stop, even if startup failed.
        _, error = self._watch.communicate(timeout=15)
        self.closed = True
        # Normally the watcher has ended all of them. This is for a watcher that was killed itself.
        left = self.ledger.end(wait=0)
        if self._watch.returncode or left:
            error = error.strip() or "private tmux watcher failed"
            raise RuntimeError(f"{self.test}: {error}" + (f"; ended {', '.join(left)}" if left else ""))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _look(path):
    """PID, start time and socket file of the server whose own socket this is. An alias of another one is refused."""
    file = _identity(path)
    result = _client(path, "display-message", "-p", "#{pid} #{start_time} #{socket_path}")
    if result.returncode:
        raise BlockingIOError("no answer yet")
    pid, started, own = result.stdout.rstrip("\n").split(" ", 2)
    real, asked = (Path(p).parent.resolve() / Path(p).name for p in (own, path))
    if real != asked or _identity(path) != file:
        raise RuntimeError("wrong private tmux server")
    return int(pid), int(started), file


def _ready(child, path):
    deadline = time.monotonic() + 3
    while child.poll() is None and time.monotonic() < deadline:
        try:
            pid, started, file = _look(path)
        except (FileNotFoundError, BlockingIOError):
            time.sleep(.02)
            continue
        if pid != child.pid or child.poll() is not None:
            raise RuntimeError("wrong private tmux server")
        return started, file
    raise RuntimeError("private tmux did not start")


def _stop(child, path, started, file):
    """End the server through its own socket. The caller reaps it, whatever happens here."""
    if child.poll() is None:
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
            try:
                ended = child.wait(timeout=1) == 0      # the test may just have ended it itself
            except subprocess.TimeoutExpired:
                ended = False
            if not ended:
                raise RuntimeError(f"private tmux {child.pid} kill-server failed: {error}") from error
    if os.path.lexists(path) and _identity(path) != file:
        raise RuntimeError("socket replaced: another server or file is on the path")


class Started:
    """Our own foreground server. -D keeps it our unreaped child, so its PID cannot be recycled before wait."""
    child = file = None

    def __init__(self, path, ledger):
        self.path, self.ledger, self.tmux = path, ledger, shutil.which("tmux")

    def start(self, config, **launch):
        self.file = None
        self.child = subprocess.Popen([self.tmux, "-D", "-f", config or os.devnull, "-S", self.path], **launch,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.ledger.add(self.child.pid, "tmux server")
        try:
            self.began, self.file = _ready(self.child, self.path)
        except BaseException:
            _reap(self.child)
            raise

    def look(self):
        if self.child and self.child.poll() is None:
            self.ledger.descend(self.child.pid, _owned)

    def reply(self, folder):
        return [str(self.path), *([self.child.pid, self.began, self.file] if self.child else [None] * 3), folder]

    def stop(self):
        """End our child and its stand-ins. A server that is not our child is reported and left alone."""
        if not self.child:
            if os.path.lexists(self.path):
                raise RuntimeError("a server or file without a launch record is on the path. It was left alone")
            return
        self.look()
        try:
            _stop(self.child, self.path, self.began, self.file)
        finally:
            _reap(self.child)
            _unlink(self.path, self.file)
            left = self.ledger.end()
        if left:
            raise RuntimeError(f"outlived the tmux server and had to be ended: {', '.join(left)}")


class Launcher:
    """A tmux for the PATH of the code under test. It hands the start of a server to the watcher. Its folder stays
    beside the socket until the test removes both. Without it, a late start would find the real tmux."""

    def __init__(self, server):
        self.server, folder = server, f"{server.path}.bin"
        os.mkdir(folder, 0o700)
        self.folder = folder
        self.listener = sockets.socket(sockets.AF_UNIX)
        self.listener.bind(os.path.join(folder, "launch"))
        self.listener.listen()
        real, path = shutil.which("tmux"), str(server.path)
        ask = shlex.join([sys.executable, "-I", os.path.abspath(__file__), "launch", os.path.join(folder, "launch"),
                          path, real])
        script = Path(folder, "tmux")
        # Most calls only read and stay in the shell. With -N tmux never starts a server on our path.
        quoted, real = shlex.quote(path), shlex.quote(real)
        script.write_text(f'''#!/bin/sh
own=
for word do case $word in
    {quoted}) own=-N;;
    new|new-s*|sta*|-S?*|*/{shlex.quote(os.path.basename(path))}) exec {ask} "$@";;
esac; done
exec {real} $own "$@"
''')
        script.chmod(0o700)

    def answer(self):
        """Start the server unless ours runs already. The answer is whether it is new, or the error."""
        link, _ = self.listener.accept()
        with link, link.makefile("rw") as line:
            try:
                ask = json.loads(line.readline())
                print(json.dumps(bool(self._start(ask))), file=line, flush=True)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                with contextlib.suppress(OSError):
                    print(json.dumps(str(error)), file=line, flush=True)

    def _start(self, ask):
        server = self.server
        if server.child and server.child.poll() is None:
            try:
                if _look(server.path)[0] == server.child.pid:
                    return
            except (OSError, RuntimeError):
                pass
            server.child.wait(timeout=1)        # it may be ending just now
        if server.child:
            _unlink(server.path, server.file)
        if os.path.lexists(server.path):
            raise RuntimeError("the socket path is taken by a server that this fixture did not start")
        server.start(ask["config"], env=ask["env"], cwd=ask["cwd"])
        return True


def _launch(control, path, real, args):
    """In place of tmux, in the process of the code under test. Only the watcher starts a server on our path."""
    flags, rest = getopt.getopt(args, "2CDhlNuVvqUc:f:L:S:T:")
    given = dict(flags)
    if os.path.realpath(given.get("-S", os.devnull)) != os.path.realpath(path):
        os.execv(real, [real, *args])
    name = rest[0] if rest else ""
    starts = name in ("new", "start") or len(name) > 4 and any(c.startswith(name) for c in ("new-session", "start-server"))
    new = False
    if starts and "-N" not in given:
        with sockets.socket(sockets.AF_UNIX) as link:
            link.settimeout(8)
            link.connect(control)
            with link.makefile("rw") as line:
                env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
                print(json.dumps(dict(config=given.get("-f"), env=env, cwd=os.getcwd())), file=line, flush=True)
                new = json.loads(line.readline() or '"the watcher ended"')
        if isinstance(new, str):
            raise RuntimeError(f"private tmux: {new}")
    # The server may end right now. -N lets the command fail then, instead of starting one that nobody owns.
    status = subprocess.run([real, "-N", *args]).returncode
    if new:
        # -D keeps an empty server. One that tmux starts itself ends with its last session.
        subprocess.run([real, "-N", "-S", path, "set-option", "-g", "exit-empty", "on"], capture_output=True)
    sys.exit(status)


def _unlink(path, file):
    if file and os.path.lexists(path) and not path.is_symlink() and _identity(path) == file:
        path.unlink()


def _environment(home, changes):
    for key in ("TMUX", "TMUX_PANE"):
        os.environ.pop(key, None)
    os.environ.update(dict.fromkeys(PRIVATE, home))
    for key, value in changes.items():
        os.environ.pop(key, None) if value is None else os.environ.update({key: value})


def _watch(owner, seconds, records):
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    settings = json.loads(sys.stdin.readline() or "null")
    if settings is None:
        return
    own = None if settings["socket"] else tempfile.mkdtemp()
    server = Started(Path(settings["socket"] or os.path.join(own, "socket")), Ledger(records))
    try:
        with tempfile.TemporaryDirectory() as home:
            launcher = None if settings["start"] else Launcher(server)
            _environment(home, settings["env"])
            if not launcher:
                server.start(settings["config"])
            try:
                _serve(server, launcher, owner, time.monotonic() + seconds, settings["config"])
            finally:
                server.stop()
    finally:
        if own and not os.path.lexists(server.path):
            os.rmdir(own)


def _serve(server, launcher, owner, deadline, config):
    folder = launcher and launcher.folder
    print(json.dumps(server.reply(folder)), flush=True)
    inputs = [sys.stdin, *([launcher.listener] if launcher else [])]
    while os.getppid() == owner:
        left = deadline - time.monotonic()
        if left <= 0:
            raise RuntimeError("private tmux fixture timed out")
        server.look()
        ready = select.select(inputs, [], [], min(left, .25))[0]
        if sys.stdin in ready:
            if not sys.stdin.readline():
                return      # the owner closed the fixture, or is lost
            server.stop()
            server.start(config)
            print(json.dumps(server.reply(folder)), flush=True)
        elif ready:
            launcher.answer()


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
        if sys.argv[1] == "launch":     # does not return
            _launch(*sys.argv[2:5], sys.argv[5:])
        _watch(int(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3]))
    except Exception as error:
        sys.exit(str(error))
