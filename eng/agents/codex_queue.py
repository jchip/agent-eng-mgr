"""Enqueue a fixed line only for an identified active local Codex thread."""

import os
from pathlib import Path
import re
import subprocess
import sys

from agents import codex_input
from domain.values import FixedLine


_STATUS_ITEMS = re.compile(
    rb'\s*\[\s*"model-with-reasoning"\s*,\s*"context-remaining"\s*,\s*"thread-id"\s*,\s*"status"\s*\]\s*')
_SCOPE = (b"HOME", b"CODEX_HOME", b"CODEX_SQLITE_HOME")
_HELP_LIMIT = 0.6


def _process_invocation(pid):
    if sys.platform == "darwin":
        return codex_input._mac_args(pid)
    if sys.platform.startswith("linux"):
        return (Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:-1],
                Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"))
    raise OSError("process arguments unavailable")


def _local_binary(pid, env):
    argv, entries = _process_invocation(pid)
    # A bare UUID can also be a name or a branch. Only use the declared built-in ID layout.
    if len(argv) != 3 or argv[1] not in (b"-c", b"--config"):
        return None
    key, sep, fields = argv[2].partition(b"=")
    if not sep or key.strip() != b"tui.status_line" or not _STATUS_ITEMS.fullmatch(fields):
        return None
    scope = {key: [] for key in _SCOPE}
    for entry in entries:
        name, sep, value = entry.partition(b"=")
        if sep and name in scope:
            scope[name].append(os.fsdecode(value))
    for key in _SCOPE:
        expected = env.get(os.fsdecode(key))
        if scope[key] != ([] if expected is None else [expected]) or (expected and not os.path.isabs(expected)):
            return None
    binary = codex_input._executable(pid)
    if not os.path.isabs(binary) or not codex_input._NATIVE.fullmatch(os.path.basename(binary)):
        return None
    file = os.stat(binary)
    return binary, file.st_dev, file.st_ino, file.st_size, file.st_mtime_ns


def _supports_queue(help_text):
    return (re.search(r"(?m)^Usage: codex queue(?: |$)", help_text) is not None
            and re.search(r"(?m)^ *--thread <THREAD>(?: |$)", help_text) is not None
            and re.search(r"(?m)^ *--message <TEXT>(?: |$)", help_text) is not None)


def verified_frame(frame, target, env):
    if frame.ready_footer():
        try:
            if _local_binary(target.processes[-1][0], env):
                return frame._replace(native_status=True)
        except (OSError, ValueError):
            pass
    return frame


def dim_placeholder(row, styled):
    """Prove the renderer's dim placeholder, distinct from identical user text."""
    parts = codex_input._SGR.split(styled)
    if row != codex_input._PLACEHOLDER or "".join(parts[::2]) != row or len(parts[0]) > 2:
        return False
    column, dim, reverse = len(parts[0]), False, False
    for state, text in zip(parts[1::2], parts[2::2]):
        for attr in codex_input._SGR_PARAMETER.findall(state or "0"):
            if attr in ("0", "2", "22"):
                dim = attr == "2"
            if attr in ("0", "7", "27"):
                reverse = attr == "7"
        end = column + len(text)
        if text and (reverse or (column < 1 and dim) or (end > 2 and not dim)):
            return False
        column = end
    return True


def deliver(delivery, target, idle, footer, line):
    """Return False only before attempting a send, so the guarded fallback stays safe."""
    if type(line) is not FixedLine:
        raise TypeError("expected a fixed line")
    if line.startswith("/") or not footer.ready or not (thread := footer.thread_id):
        return False
    pid = target.processes[-1][0]
    try:
        executable = _local_binary(pid, delivery.env)
        if executable is None or not _supports_queue(delivery.run(executable[0], "queue", "--help", limit=_HELP_LIMIT)):
            return False
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if _local_binary(pid, delivery.env) != executable:
        raise codex_input.Refused("Codex executable or launch settings changed before queueing", 2)
    delivery.recheck(target)
    if delivery.capture(target) != idle:
        raise codex_input.Refused("Codex composer or thread changed before queueing", 2)
    delivery.attempted = True
    receipt = delivery.run(executable[0], "queue", "--thread", thread, "--message", str(line))
    if not re.fullmatch(rf"Queued message [\w-]+ for thread {re.escape(thread)}\.", receipt.strip()):
        raise codex_input.Refused("Codex did not confirm queueing to the verified thread")
    return True
