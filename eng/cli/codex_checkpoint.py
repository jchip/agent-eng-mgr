"""Deliver a lead checkpoint through the guarded native Codex composer."""
import subprocess
import time

from domain.errors import No
from domain.values import ActionKind, FixedLine
from store.db import DatabaseError
from . import codex_input as native


def lead_reset(folder, who, seen, line, ready, authorized):
    """Run checkpoint actions through the native sender under the loop's write lock."""
    allowed = (ActionKind.LEAD_SAVE, ActionKind.CLEAR, ActionKind.LEAD_RESTORE)
    if type(line) is not FixedLine or not any(
            line == FixedLine(action, who, program=native._PROGRAM, folder=folder) for action in allowed):
        return "blocked"
    pid, birth = seen["_model_identity"][:2]
    delivery = native.Delivery(folder, who, True, pid, time.monotonic() + native._LIMIT)
    try:
        target = delivery.resolve()
        if (target.processes[-1] != (pid, birth) or list(target.pane[:3]) != [*seen["pin"][0], seen["pane"]]):
            return "blocked"
        with native._pane_lock(*target.pane[:3]):
            delivery.deliver(line, target, reset=(seen["session"], ready, authorized))
    except (native.Refused, No, OSError, ValueError, TypeError, DatabaseError, subprocess.SubprocessError):
        return "uncertain" if delivery.attempted else "blocked"
    return "sent"
