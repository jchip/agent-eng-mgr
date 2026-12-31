"""Add context use to an agy reading from the status files that its own process saves in the team folder."""

import math
import os
import re
import subprocess
import time

from agents import integration_check, statusline
from agents.claude_probe import process_started
from agents.codex_snapshot import _started_at
from domain.assistants import PROFILES
from domain.errors import No


_OWNER = re.compile(r"agy-([1-9][0-9]{0,9})\.owner\.json")
_BAD = (*integration_check._BAD, No, OverflowError, StopIteration, subprocess.SubprocessError)


def _process(tmux, cfg, pane):
    """The PID and birth token of the live agy that the pane started itself."""
    pid, dead, command = tmux(cfg, "display-message", "-p", "-t", pane,
                              "#{pane_pid} #{pane_dead} #{pane_current_command}").split()
    birth = process_started(int(pid))
    if dead != "0" or os.path.basename(command) != PROFILES["agy"].foreground or not birth:
        raise ValueError("no live agy process")
    return int(pid), birth


def _owner(status, pid, birth):
    """The conversation that this process run recorded."""
    owner, _ = integration_check._read(status, f"agy-{pid}.owner.json", 0, time.time())
    session = owner["conversation_id"]
    if not birth or owner["birth"] != birth or not statusline.SAFE_ID.fullmatch(session):
        raise ValueError("owner of another process")
    return session


def _shared(status, pid, session):
    """Another live process has the same conversation, so its file may hold the numbers of either."""
    for name in os.listdir(status):
        if (found := _OWNER.fullmatch(name)) and (other := int(found[1])) != pid:
            try:
                if _owner(status, other, process_started(other)) == session:
                    return True
            except _BAD:
                continue
    return False


def _percent(value):
    return type(value) in (int, float) and 0 <= value <= 100


def metrics(payload):
    """The valid context fields. A malformed one counts as unknown."""
    context = payload.get("context_window")
    if not isinstance(context, dict):
        return {}
    found = {}
    left, used, size = map(context.get, ("remaining_percentage", "used_percentage", "context_window_size"))
    if not _percent(left):
        left = 100 - used if _percent(used) else None
    if left is not None:
        found["context_left"] = math.floor(left + 0.5)
    if type(size) is int and size > 0:
        found["context_window_size"] = size
    return found


def _saved(folder, pid, birth):
    with integration_check.open_status(folder) as (team, status):
        session = _owner(status, pid, birth)
        payload, _ = integration_check._read(status, f"agy-{session}.json", _started_at(birth), time.time())
        if (payload["conversation_id"] != session or not integration_check._matches_workspace(payload, integration_check._identity(team))
                or _shared(status, pid, session) or _owner(status, pid, birth) != session):
            return {}
        return metrics(payload)


def with_context(probe, tmux, cfg, pane, folder):
    """Observe the pane, and add metrics only if one process had it from before the reading until after the files."""
    def attempt(read):
        try:
            return read()
        except _BAD:
            return None
    process = attempt(lambda: _process(tmux, cfg, pane)) if pane else None
    seen = probe(tmux, cfg, pane)
    if process and seen["state"] != "gone":
        found = attempt(lambda: _saved(folder(), *process))
        if found and attempt(lambda: _process(tmux, cfg, pane)) == process:
            return {**seen, **found}
    return seen
