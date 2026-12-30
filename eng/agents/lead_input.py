"""Trusted built-in senders of fixed lines to external leads."""
from collections.abc import Callable
from dataclasses import dataclass
import os
import subprocess
import sys

from domain.assistants import PROFILES


@dataclass(frozen=True)
class LeadSender:
    script: str
    options: tuple
    failure: Callable


def _codex_failure(code, kind, context_left):
    if kind == "alert" and context_left is None and code == 2:
        return "unavailable"
    return "uncertain" if code == 5 else "blocked"


def _agy_failure(code, kind, context_left):
    return "uncertain"


SENDERS = {
    "codex": LeadSender("agents/codex_input.py", (), _codex_failure),
    "agy": LeadSender("type_line.py", ("--prompt", ">"), _agy_failure),
}


def available(agent):
    chosen = PROFILES.get(agent)
    return bool(chosen and (not chosen.external or agent in SENDERS))


def send(agent, line, who, kind, context_left, program, folder):
    """Return sent, blocked, uncertain or unavailable. Only blocked may be retried."""
    chosen, sender = PROFILES.get(agent), SENDERS.get(agent)
    if not chosen or not chosen.external or not sender:
        return "unavailable"
    args = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(program)), sender.script),
            "--dir", folder, "--from", who, *sender.options, "--lead"]
    try:
        result = subprocess.run(args, input=str(line), text=True, capture_output=True, timeout=8)
    except (OSError, subprocess.TimeoutExpired):
        return "uncertain"
    return "sent" if result.returncode == 0 else sender.failure(result.returncode, kind, context_left)
