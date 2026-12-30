"""Trusted built-in senders of fixed lines to external leads."""
import os
import subprocess
import sys

from agents.adapters import adapter
from domain.errors import ValidationError
from domain.values import FixedLine


def _registered(agent):
    if agent is None:
        return None
    try:
        return adapter(agent)
    except ValidationError:
        return None


def available(agent):
    chosen = _registered(agent)
    return bool(chosen and (not chosen.profile.external or chosen.lead_sender is not None))


def send(agent, line, who, kind, context_left, program, folder):
    """Return sent, blocked, uncertain or unavailable. Only blocked may be retried."""
    if type(line) is not FixedLine:
        raise TypeError("expected a fixed line")
    chosen = _registered(agent)
    if not chosen or chosen.lead_sender is None:
        return "unavailable"
    sender = chosen.lead_sender
    args = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(program)), sender.script),
            "--dir", folder, "--from", who, *sender.options, "--lead"]
    try:
        result = subprocess.run(args, input=str(line), text=True, capture_output=True, timeout=8)
    except (OSError, subprocess.TimeoutExpired):
        return "uncertain"
    if result.returncode == 0:
        return "sent"
    try:
        outcome = sender.failure(result.returncode, kind, context_left)
    except Exception:
        return "uncertain"  # The sender may already have typed the line.
    return outcome if type(outcome) is str and outcome in ("blocked", "uncertain", "unavailable") else "uncertain"
