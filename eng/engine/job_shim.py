"""Detached supervisor for one run. Only the parent of the command signals it and the processes that come from it."""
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

sys.path.append(str(Path(__file__).resolve().parents[1]))      # it runs isolated, as a script
from engine.job_progress import Progress

LOG_LIMIT = 1 << 20
CHUNK = 65536
GRACE = 2                       # seconds after TERM, and again after KILL
# The hard limit also counts the time in which the computer sleeps.
CLOCK = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)
TRUNCATED = b"\n[AEM: log truncated at the per-run size limit]\n"


class LogOutput:
    def __init__(self, file, pattern, progress):
        self.file, self.progress = file, progress
        self.needle = pattern.encode() if pattern else b""
        self.tail = b""
        self.match = self.truncated = False
        self.error = None

    def write(self, chunk):
        self.progress.output(chunk)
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
            self.file.flush()           # the log is read while the job runs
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
        return -1, "cancelled", False
    child = subprocess.Popen([*spec["gate"], *argv], cwd=spec["cwd"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    fd, progress, result, ssh = child.stdout.fileno(), output.progress, None, False
    deadline = time.clock_gettime(CLOCK) + spec["timeout"]
    while child.poll() is None:
        left = deadline - time.clock_gettime(CLOCK)
        if cancel.exists() or left <= 0:
            fd, ssh = stop(child.pid, fd, output)
            result = "cancelled" if cancel.exists() else "timed out"
            break
        fd = pump(fd, output, min(0.1, left))
        progress.tick(child.pid)
    if fd is not None:
        drain_buffer(fd, output)
    child.stdout.close()
    if result:
        try:
            child.wait(GRACE)
        except subprocess.TimeoutExpired:       # not even KILL ended it
            child.returncode = -signal.SIGKILL
    progress.finish(ssh, settle(child.pid, progress) is None)
    return child.returncode, summary(result or ("refused" if child.returncode == 126 else "finished"), progress), bool(
        result and progress.survivors)


def settle(root, progress):
    """What is left after the end, or None if that can't be read. The last processes may take a moment."""
    for _ in range(5):
        found = progress.look(root)
        if found is not None and not found:
            break
        time.sleep(0.1)
    return found


def stop(root, fd, output):
    """TERM, then KILL, for the group and for descendants with a group of their own. Returns (fd, whether an ssh was stopped).

    The caller must not have reaped root: until then nobody else can get its process group ID. Nothing holds the ID of a
    process outside the group. It is signalled only right after a look that shows the same process."""
    progress, outside, ssh = output.progress, {}, False
    for sig in (signal.SIGTERM, signal.SIGKILL):
        signalled, until = None, time.monotonic() + GRACE
        while signalled is None or (left := until - time.monotonic()) > 0:
            if signalled is not None:
                fd = pump(fd, output, min(0.2, left))
            found = progress.look(root)
            if found is not None:
                # A descendant loses its place in the family when its parent ends.
                outside = {pid: p for pid, p in progress.known.items()
                           if (pid in found and p.group != root) or (pid in outside and outside[pid].same(p))}
                if not found and not outside:
                    return fd, ssh
                ssh = ssh or any(p.name == "ssh" for p in [*found.values(), *outside.values()])
                for pid in outside.keys() - (signalled or set()):
                    send(os.kill, pid, sig)
            if signalled is None:
                send(os.killpg, root, sig)
                signalled = set()
            if found is not None:
                signalled |= outside.keys()
    return fd, ssh


def send(kill, target, sig):
    try:
        kill(target, sig)
    except (ProcessLookupError, PermissionError):
        pass                    # it has ended, is a zombie or isn't ours. The next look tells


def summary(result, progress):
    if progress.survivors:
        result += "; still alive: " + ", ".join(progress.survivors)
    if progress.ssh:
        result += "; it used ssh, so the remote side may still run"
    return result


def main():
    os.umask(0o077)
    base = Path(sys.argv[1])
    changed = match = uncertain = False
    try:
        spec = json.load(sys.stdin)
        if spec.get("sha256"):
            changed = digest(spec["argv"][0]) != spec["sha256"]
        with base.open("xb") as log:
            output = LogOutput(log, spec.get("match"), Progress(base))
            rc, result, uncertain = execute(spec, base, output)
            match = output.match
            if output.error:
                raise output.error
    except Exception as error:
        rc, result = -1, str(error)
    temp = base.with_suffix(".tmp")
    temp.write_text(json.dumps(dict(rc=rc, result=result, ended=time.time(), changed=changed, match=match,
                               **({"uncertain": True} if uncertain else {}))))
    temp.replace(base.with_suffix(".exit"))


if __name__ == "__main__":
    main()
