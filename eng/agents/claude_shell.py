"""The process behind Claude Code's `shell` status. Paths are read to attribute and never leave this module."""
import os
import re
import subprocess
import sys

from .claude_probe import process_started, process_started_at
from .process_tree import table

# Claude Code sends a shell tool's output to its own task file.
_TASK = re.compile(r"/claude-%d/[^/]+/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/tasks/[A-Za-z0-9_-]+\.output" % os.getuid())
_TIMEOUT = 3


def _outputs(pids):
    """{pid: [files behind stdout and stderr]}. A process that can't be inspected is absent."""
    found = {}
    if sys.platform.startswith("linux"):
        for pid in pids:
            try:
                found[pid] = [os.readlink(f"/proc/{pid}/fd/{fd}") for fd in (1, 2)]
            except OSError:
                pass
        return found
    # lsof exits 1 when one process is gone, so the rows count and not the status.
    out = subprocess.run(["/usr/sbin/lsof", "-a", "-n", "-P", "-w", "-p", ",".join(map(str, pids)), "-d", "1,2", "-Fpn"],
                         capture_output=True, text=True, errors="replace", timeout=_TIMEOUT).stdout
    pid = None
    for row in out.splitlines():
        if row[:1] == "p":
            pid = int(row[1:])
            found[pid] = []
        elif row[:1] == "n" and pid:
            found[pid].append(row[1:])
    return found


def background(owner, birth):
    """{shell_pid, shell_started_at} of the only background command of this session process, else {}."""
    try:
        if process_started(owner) != birth:
            return {}
        # A command leads its own process group. MCP servers and helpers stay in the assistant's.
        children = {pid: process_started(pid) for pid, (parent, _) in table().items()
                    if parent == owner and os.getpgid(pid) == pid}
        if not children or not all(children.values()):
            return {}
        files = _outputs(list(children))
        if set(children) - set(files):
            return {}  # an uninspected child could be a second command
        matches = [pid for pid in children if any(_TASK.search(name) for name in files[pid])]
        if len(matches) != 1:
            return {}
        pid = matches[0]
        if process_started(owner) != birth or process_started(pid) != children[pid]:
            return {}
        return dict(shell_pid=pid, shell_started_at=float(process_started_at(children[pid])))
    except (OSError, ValueError, IndexError, StopIteration, subprocess.SubprocessError):
        return {}
