"""Forward MCP stdin and retain the latest statusline snapshot."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading


STATE_KEY = "com.openai/codex-statusline-state"


def snapshot_from(line):
    try:
        message = json.loads(line.decode())
        if message["method"] == "resources/read":
            snapshot = message["params"]["_meta"][STATE_KEY]
            thread_id = snapshot["thread"]["id"]
            if isinstance(thread_id, str) and thread_id:
                return snapshot
    except (KeyError, TypeError, ValueError, RecursionError):
        pass


def save_snapshot(path, snapshot):
    temporary = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".snapshot-", delete=False) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            json.dump(snapshot, stream, allow_nan=False)
        temporary.replace(path)
        temporary = None
    except (OSError, ValueError, RecursionError):
        pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


class Snapshots:
    def __init__(self, path):
        self.path = path
        self.ready = threading.Condition()
        self.pending = None
        self.closed = False
        self.writer = threading.Thread(target=self.write, daemon=True)
        self.writer.start()

    def observe(self, line):
        snapshot = snapshot_from(line)
        if snapshot is not None:
            with self.ready:
                if not self.closed:
                    self.pending = snapshot
                    self.ready.notify()

    def write(self):
        while True:
            with self.ready:
                self.ready.wait_for(lambda: self.closed or self.pending is not None)
                snapshot, self.pending = self.pending, None
            if snapshot is None:
                return
            save_snapshot(self.path, snapshot)

    def close(self):
        with self.ready:
            self.closed = True
            self.ready.notify()
        self.writer.join(timeout=1)


def forward(destination, snapshots):
    line = bytearray()
    try:
        with destination:
            while data := os.read(sys.stdin.fileno(), 65536):
                *complete, tail = data.split(b"\n")
                for part in complete:
                    line.extend(part)
                    snapshots.observe(line)
                    line.clear()
                line.extend(tail)
                remaining = memoryview(data)
                while remaining:
                    remaining = remaining[os.write(destination.fileno(), remaining):]
            if line:
                snapshots.observe(line)
    except OSError:
        pass


class Terminated(Exception):
    pass


def run(path, command):
    stopping = waiting = False

    def stop(_signum, _frame):
        nonlocal stopping
        if not stopping:
            stopping = True
            if waiting:
                raise Terminated

    signal.signal(signal.SIGTERM, stop)
    child = subprocess.Popen(command, stdin=subprocess.PIPE, bufsize=0)
    snapshots = Snapshots(path)
    threading.Thread(target=forward, args=(child.stdin, snapshots), daemon=True).start()
    try:
        # Defer interruption until the child can be reaped, including during launch.
        try:
            waiting = True
            if stopping:
                raise Terminated
            status = child.wait()
        finally:
            waiting = False
    except Terminated:
        child.terminate()
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        status = -signal.SIGTERM
    finally:
        snapshots.close()
    return status if status >= 0 else 128 - status


def main(args):
    if len(args) < 2:
        print("usage: codex_relay.py SNAPSHOT EXECUTABLE [ARG ...]", file=sys.stderr)
        return 2
    try:
        return run(Path(args[0]), args[1:])
    except OSError as error:
        print(f"codex_relay: {error}", file=sys.stderr)
        return 127 if isinstance(error, FileNotFoundError) else 126


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
