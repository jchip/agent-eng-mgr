"""Enqueue a fixed line only for an identified active local Codex thread."""

import os
import re
import subprocess

from agents import codex_input, codex_layout
from domain.values import FixedLine


_HELP_LIMIT = 0.6


def _local_binary(pid, env):
    """The executable and declared layout, which must both stay the same until the message is queued."""
    layout = codex_layout.declared(pid, env)
    binary = codex_input._executable(pid)
    if not layout or not os.path.isabs(binary) or not codex_input._NATIVE.fullmatch(os.path.basename(binary)):
        return None
    file = os.stat(binary)
    return binary, layout, file.st_dev, file.st_ino, file.st_size, file.st_mtime_ns


def _supports_queue(help_text):
    return (re.search(r"(?m)^Usage: codex queue(?: |$)", help_text) is not None
            and re.search(r"(?m)^ *--thread <THREAD>(?: |$)", help_text) is not None
            and re.search(r"(?m)^ *--message <TEXT>(?: |$)", help_text) is not None)


def deliver(delivery, target, idle, footer, line):
    """Return False only before attempting a send, so the guarded fallback stays safe."""
    if type(line) is not FixedLine:
        raise TypeError("expected a fixed line")
    if line.startswith("/") or not (thread := footer.thread_id):
        return False
    # A verified welcome can name its new thread before Codex creates a rollout.
    if idle.fresh():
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
    delivery.recheck(target, "before queueing")
    if delivery.capture(target) != idle:
        raise codex_input.Refused("Codex composer or thread changed before queueing", 2)
    delivery.attempted = True
    receipt = delivery.run(executable[0], "queue", "--thread", thread, "--message", str(line))
    if not re.fullmatch(rf"Queued message [\w-]+ for thread {re.escape(thread)}\.", receipt.strip()):
        raise codex_input.Refused("Codex did not confirm queueing to the verified thread")
    return True
