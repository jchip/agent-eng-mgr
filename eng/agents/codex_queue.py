"""Enqueue a fixed line only for an identified active local Codex thread."""

import os
import re
import subprocess
from typing import NamedTuple, Optional

from agents import codex_input, codex_layout, codex_snapshot
from agents.claude_probe import process_started_at
from domain.values import FixedLine


_HELP_LIMIT = 0.6


class Report(NamedTuple):
    """What Codex itself told the relay of its launch. Without a good and recent snapshot there is no thread."""
    thread: Optional[str] = None
    ready: bool = False


def _reported(delivery, target):
    """The report of this very process for this member or lead, or None if its launch has no relay."""
    pid, birth = target.processes[-1]
    argv, entries = (list(map(os.fsdecode, words)) for words in codex_layout._invocation(pid))
    # The placement was verified before, so only its own pane and name count here.
    pane, who = target.pane[2], delivery.who
    cfg = {"meta": {"lead_panes": {who: pane}} if delivery.lead else {}, "members": {} if delivery.lead else {who: {"pane": pane}}}
    path = codex_snapshot._path(cfg, pane, argv, entries, {**delivery.env, "ENG_DIR": delivery.folder})
    if not path:
        return Report() if codex_layout.builtin(argv[1:]) else None
    saved = codex_snapshot._saved(path, process_started_at(birth))
    found = saved and codex_snapshot.metrics(saved[0])
    return Report(found[0], saved[0]["thread"]["agent"]["state"] == "ready") if found else Report()


def _thread(frame, footer, report):
    """The thread to queue to, or None for the guarded composer. With a relay, its report must name it."""
    if report is None or not report.thread:
        return footer.thread_id if report is None else None
    if footer.thread_id:
        if footer.thread_id != report.thread or not report.ready:
            raise codex_input.Refused("Codex footer and status snapshot disagree", 2)
        return report.thread
    below = set(re.findall(codex_input.THREAD_ID, "\n".join(frame.rows[frame.y + 1:])))
    return report.thread if report.ready and not below - {report.thread} else None


def _local_binary(pid, env, relayed):
    """The executable and launch, which must both stay the same until the message is queued."""
    # A custom provider draws a footer of unknown layout. Its relay names the thread instead.
    layout = codex_layout.declared(pid, env) or (relayed and codex_layout.local(pid, env))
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
    if line.startswith("/"):
        return False
    # A verified welcome can name its new thread before Codex creates a rollout.
    if idle.fresh():
        return False
    pid = target.processes[-1][0]
    try:
        report = _reported(delivery, target)
        if not (thread := _thread(idle, footer, report)):
            return False
        executable = _local_binary(pid, delivery.env, report)
        if executable is None or not _supports_queue(delivery.run(executable[0], "queue", "--help", limit=_HELP_LIMIT)):
            return False
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if _local_binary(pid, delivery.env, report) != executable:
        raise codex_input.Refused("Codex executable or launch settings changed before queueing", 2)
    delivery.recheck(target, "before queueing")
    if delivery.capture(target) != idle:
        raise codex_input.Refused("Codex composer or thread changed before queueing", 2)
    if _reported(delivery, target) != report:
        raise codex_input.Refused("Codex status snapshot changed or expired before queueing", 2)
    delivery.attempted = True
    receipt = delivery.run(executable[0], "queue", "--thread", thread, "--message", str(line))
    if not re.fullmatch(rf"Queued message [\w-]+ for thread {re.escape(thread)}\.", receipt.strip()):
        raise codex_input.Refused("Codex did not confirm queueing to the verified thread")
    return True
