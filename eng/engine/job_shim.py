"""Detached supervisor for one run. Only the parent of the command signals it."""
from array import array
import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import termios
import time


LOG_LIMIT = 1 << 20
CHUNK = 65536
TRUNCATED = b"\n[AEM: log truncated at the per-run size limit]\n"


class LogOutput:
    def __init__(self, file, pattern):
        self.file = file
        self.needle = pattern.encode() if pattern else b""
        self.tail = b""
        self.match = self.truncated = False
        self.error = None

    def write(self, chunk):
        if self.needle and not self.match:
            data = self.tail + chunk
            self.match = self.needle in data
            self.tail = data[1 - len(self.needle):] if len(self.needle) > 1 else b""
        if self.truncated or self.error:
            return
        try:
            room = LOG_LIMIT - self.file.tell()
            self.file.write(chunk[:room])
            if len(chunk) > room:
                self.file.seek(LOG_LIMIT - len(TRUNCATED))
                self.file.write(TRUNCATED)
                self.truncated = True
        except OSError as error:
            # Continue draining so a log write error cannot stall the command.
            self.error = error


def pump(fd, output, wait):
    readable, _, _ = select.select([] if fd is None else [fd], [], [], wait)
    if readable:
        chunk = os.read(fd, CHUNK)
        if not chunk:
            return None
        output.write(chunk)
    return fd


def drain_buffer(fd, output):
    # Read the bytes already in the pipe. A background process may still hold its write end.
    count = array("i", [0])
    fcntl.ioctl(fd, termios.FIONREAD, count)
    left = count[0]
    while left:
        chunk = os.read(fd, min(left, CHUNK))
        if not chunk:
            break
        output.write(chunk)
        left -= len(chunk)


def digest(path):
    sha = hashlib.sha256()
    with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NONBLOCK)) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("expected a regular file")
        while chunk := stream.read(65536):
            sha.update(chunk)
    return sha.hexdigest()


def execute(spec, base, output):
    argv = spec["argv"]
    if spec["script"]:
        script = base.with_suffix(".sh")
        with script.open("x") as f:
            f.write(spec["script"])
        argv = ["/bin/sh", str(script)]
    cancel = base.with_suffix(".cancel")
    if cancel.exists():
        return -1, "cancelled"
    with subprocess.Popen([*spec["gate"], *argv], cwd=spec["cwd"], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True) as child:
        fd = child.stdout.fileno()
        deadline = time.monotonic() + spec["timeout"]
        result = None
        while child.poll() is None:
            if cancel.exists() or time.monotonic() >= deadline:
                # The unreaped child pins its process group ID until wait().
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    try:
                        os.killpg(child.pid, sig)
                    except ProcessLookupError:
                        break
                    except PermissionError:
                        # Some systems return EPERM for a group with only a zombie.
                        if child.poll() is not None:
                            break
                        child.send_signal(sig)
                    if sig == signal.SIGTERM:
                        grace = time.monotonic() + 2
                        while (left := grace - time.monotonic()) > 0:
                            fd = pump(fd, output, left)
                child.wait()
                result = "cancelled" if cancel.exists() else "timed out"
                break
            fd = pump(fd, output, min(0.1, max(0, deadline - time.monotonic())))
        if fd is not None:
            drain_buffer(fd, output)
        return child.returncode, result or ("refused" if child.returncode == 126 else "finished")


def main():
    os.umask(0o077)
    base = Path(sys.argv[1])
    changed = match = False
    try:
        spec = json.load(sys.stdin)
        if spec.get("sha256"):
            changed = digest(spec["argv"][0]) != spec["sha256"]
        with base.open("xb") as log:
            output = LogOutput(log, spec.get("match"))
            rc, result = execute(spec, base, output)
            match = output.match
            if output.error:
                raise output.error
    except Exception as error:
        rc, result = -1, str(error)
    temp = base.with_suffix(".tmp")
    temp.write_text(json.dumps(dict(rc=rc, result=result, ended=time.time(), changed=changed, match=match)))
    temp.replace(base.with_suffix(".exit"))


if __name__ == "__main__":
    main()
