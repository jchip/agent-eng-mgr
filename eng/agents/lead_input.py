"""Trusted built-in senders of fixed lines to external leads."""
import os
import subprocess
import sys

from agents.adapters import adapter
from domain.errors import ValidationError
from domain.values import DeliveryStage, FixedLine, PLAIN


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


def reset_observation(tmux, cfg, seen, folder):
    chosen = _registered(seen["agent"]) if seen else None
    return chosen.reset_observer(tmux, cfg, seen, folder) if chosen and chosen.reset_observer else seen


def reset(tmux, cfg, seen, line, ready, authorized, folder):
    """Send a checkpoint action through its registered adapter."""
    chosen = _registered(seen["agent"])
    if type(line) is FixedLine and chosen and chosen.reset_sender:
        return chosen.reset_sender(tmux, cfg, seen["pane"], folder, seen["pin"][0], seen, line, ready, authorized)
    return "blocked"


def send(agent, line, who, kind, context_left, program, folder, *, log=None):
    """Return sent, blocked, uncertain or unavailable. Only blocked may be retried."""
    if type(line) is not FixedLine:
        raise TypeError("expected a fixed line")
    chosen = _registered(agent)
    if not chosen or chosen.lead_sender is None:
        return "unavailable"
    sender = chosen.lead_sender
    args = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(program)), sender.script),
            "--dir", folder, "--from", who, *sender.options, "--lead"]

    def finish(outcome, field, detail):
        if log is not None and PLAIN.fullmatch(who) and PLAIN.fullmatch(agent) and kind in ("notice", "alert", "compact"):
            try:
                log(f"LEAD-DELIVERY {who} kind={kind} adapter={agent} outcome={outcome} {field}={detail}")
            except OSError:
                pass  # A log failure must preserve the delivery outcome.
        return outcome

    codex = agent == "codex"
    try:
        result = subprocess.run(args, input=str(line), text=True, capture_output=True, timeout=12 if codex else 8)
    except subprocess.TimeoutExpired:
        return finish("uncertain", "stage", DeliveryStage.TIMEOUT.value)
    except OSError:
        return finish("uncertain", "stage", "unknown")
    if result.returncode == 0:
        route = (getattr(result, "stdout", "") or "").removesuffix("\n")
        return finish("sent", "route", route if route in ("queued", "typed") else "unknown")
    try:
        outcome = sender.failure(result.returncode, kind, context_left)
    except Exception:
        outcome = "uncertain"  # The sender may already have typed the line.
    if type(outcome) is not str or outcome not in ("blocked", "uncertain", "unavailable"):
        outcome = "uncertain"
    stage = "unknown"
    if codex:
        try:
            stage = DeliveryStage((getattr(result, "stderr", "") or "").removesuffix("\n")).value
        except ValueError:
            pass
    return finish(outcome, "stage", stage)
