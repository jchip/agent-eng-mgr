"""Detached supervisor for one run. Only the parent of the command signals it."""
import hashlib
import json
import stat
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def matched(path, pattern):
    if not path or not Path(path).is_file():
        return False
    with open(path, "rb") as stream:
        needle = pattern.encode()
        tail = b""
        while chunk := stream.read(65536):
            data = tail + chunk
            if needle in data:
                return True
            tail = data[-len(needle):]
    return False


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
                          stdout=output, stderr=subprocess.STDOUT, start_new_session=True) as child:
        deadline = time.monotonic() + spec["timeout"]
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
                        time.sleep(2)
                return child.wait(), "cancelled" if cancel.exists() else "timed out"
            time.sleep(0.1)
        return child.returncode, "refused" if child.returncode == 126 else "finished"


def main():
    os.umask(0o077)
    base = Path(sys.argv[1])
    changed = match = False
    try:
        spec = json.load(sys.stdin)
        if spec.get("sha256"):
            changed = digest(spec["argv"][0]) != spec["sha256"]
        with base.open("xb") as output:
            rc, result = execute(spec, base, output)
        if spec.get("match"):
            match = matched(base, spec["match"])
    except Exception as error:
        rc, result = -1, str(error)
    temp = base.with_suffix(".tmp")
    temp.write_text(json.dumps(dict(rc=rc, result=result, ended=time.time(), changed=changed, match=match)))
    temp.replace(base.with_suffix(".exit"))


if __name__ == "__main__":
    main()
