"""Pair agy activity and context with the current foreground process and conversation."""

import math
import os
import re
import subprocess
import time

from agents import agy_owner, codex_input, integration_check, statusline
from agents.agy_status import _EFFORT, _PAREN_EFFORT
from agents.claude_probe import process_started
from agents.codex_snapshot import _started_at
from domain.assistants import PROFILES
from domain.errors import No


_OWNER = re.compile(r"agy-([1-9][0-9]{0,9})\.owner\.json")
_BAD = (*integration_check._BAD, No, OverflowError, StopIteration, subprocess.SubprocessError)


def _foreground(root, tty, agy, table):
    """Verify the job in one process table and identify any descendants that could not be read."""
    _, group, foreground, at = table[root]
    # Without a separate job, a shell's background processes may share its foreground group.
    if at != tty or min(group, foreground) <= 0 or group == foreground:
        raise ValueError("no separate foreground job on this pane")
    job = {pid for pid, (_, pgid, _, at) in table.items() if pgid == foreground and at == tty}
    if any(table[pid][2] != foreground for pid in job):
        raise ValueError("foreground job changed")
    identities, missing = {}, set()
    for pid in job:
        try:
            identities[pid] = agy_owner.process(pid)
        except OSError as exc:
            if not isinstance(exc, (FileNotFoundError, ProcessLookupError)) and exc.args != ("process unavailable",):
                raise
            missing.add(pid)
    [pid] = [member for member, (name, _) in identities.items() if name == agy]
    chain = tuple(codex_input._ancestors(pid, table))
    chain = chain[:chain.index(root) + 1]
    if (missing.intersection(chain) or any(parent != table[member][0] for member, (_, parent) in identities.items())
            or any(table[step][2:] != (foreground, tty) for step in chain)
            or any(pid not in codex_input._ancestors(other, table) for other in job.difference(chain))
            or not (birth := process_started(pid))):
        raise ValueError("unverified foreground agy")
    return (pid, birth), (foreground, chain), identities, missing


def _process(tmux, cfg, pane):
    """The live agy and the pane or foreground job that identifies it."""
    def pane_fields():
        pid, dead, command, device = tmux(cfg, "display-message", "-p", "-t", pane,
                                         "#{pane_pid} #{pane_dead} #{pane_current_command} #{pane_tty}").split()
        return int(pid), dead, command, device

    def process_table():
        return codex_input.process_table(
            lambda *words: subprocess.run(words, capture_output=True, text=True, check=True, timeout=10).stdout)

    root, dead, command, device = pane_fields()
    if dead != "0" or root <= 0 or not device.startswith("/dev/") or not (root_birth := process_started(root)):
        raise ValueError("no live agy process")
    agy = PROFILES["agy"].foreground
    root_identity = agy_owner.process(root)
    if root_identity[0] == agy and os.path.basename(command) == agy:
        return (root, root_birth), (device,)
    if root_identity[0] not in agy_owner.SHELLS:
        raise ValueError("pane process is not an interactive shell")

    table, tty = process_table(), device.removeprefix("/dev/")
    process, (foreground, chain), identities, missing = _foreground(root, tty, agy, table)
    if missing:
        # Only missing descendants may disappear. The rest of the job must still agree.
        again = process_table()
        if (missing.intersection(again) or any(again.get(pid) != table[pid] for pid in identities.keys() | set(chain))
                or _foreground(root, tty, agy, again) != (process, (foreground, chain), identities, set())):
            raise ValueError("foreground job changed")
        pid, alive, _, terminal = pane_fields()
        if ((pid, alive, terminal) != (root, dead, device) or process_started(root) != root_birth
                or agy_owner.process(root) != root_identity):
            raise ValueError("pane process changed")
    return process, (device, root_birth, foreground, chain)


def _owner(status, pid, birth):
    """The current conversation and its start boundary, if still awaiting a status line."""
    owner, stamp = integration_check._read(status, f"agy-{pid}.owner.json", 0, time.time())
    session = owner["conversation_id"]
    if not birth or owner["birth"] != birth or not statusline.SAFE_ID.fullmatch(session):
        raise ValueError("owner of another process")
    return session, stamp if owner.get("starting") is True else 0


def _shared(status, pid, session):
    """Another live process has the same conversation, so its file may hold the numbers of either."""
    for name in os.listdir(status):
        if (found := _OWNER.fullmatch(name)) and (other := int(found[1])) != pid:
            try:
                if _owner(status, other, process_started(other))[0] == session:
                    return True
            except _BAD:
                continue
    return False


def _percent(value):
    return type(value) in (int, float) and 0 <= value <= 100


def _model(payload):
    model = payload.get("model")
    name = model.get("display_name") if isinstance(model, dict) else None
    if not isinstance(name, str) or not name.strip() or len(name) > 256 or not name.isprintable():
        return {}
    name = name.strip()
    effort = payload.get("effort")
    if isinstance(effort, dict):
        effort = effort.get("level")
    level = effort.casefold() if isinstance(effort, str) and _EFFORT.fullmatch(effort) else None
    if match := _PAREN_EFFORT.fullmatch(name):
        name, suffix = match[1].rstrip(), match[2].casefold()
        level = suffix if not level or level == suffix else None
    return {"model": name, **({"effort": level} if level else {})}


def metrics(payload):
    """Keep reported totals separate from percentages, which use a different denominator."""
    found = _model(payload)
    context = payload.get("context_window")
    if not isinstance(context, dict):
        return found
    for side in ("input", "output"):
        count = context.get(f"total_{side}_tokens")
        if type(count) is int and count >= 0:
            found[f"context_{side}_tokens"] = count
    left, used, size = map(context.get, ("remaining_percentage", "used_percentage", "context_window_size"))
    if not _percent(left):
        left = 100 - used if _percent(used) else None
    if left is not None:
        found["context_left"] = math.floor(left + 0.5)
    if type(size) is int and size > 0:
        found["context_window_size"] = size
    return found


def _hook(status, session, since, now):
    try:
        data, stamp = integration_check._read(status, f"agy-{session}.event.json", since, now)
        if event := integration_check._event("agy", session, data, since, stamp):
            if event[2] == "SessionStart":
                return event[:2], "reset"
            if event[2] == "PreInvocation":
                return event[:2], "busy"
            if event[2] == "Stop" and "fully_idle" in data:
                return event[:2], "idle" if data["fully_idle"] else "busy"
    except _BAD:
        pass
    return (0, 0), None


def _signals(team, status, session, since, now):
    try:
        payload, stamp = integration_check._read(status, f"agy-{session}.json", 0, now)
    except FileNotFoundError:
        stamp = 0
    if not stamp or stamp < since:
        payload, stamp = {}, 0
    elif (payload["conversation_id"] != session
          or not integration_check._matches_workspace(payload, integration_check._identity(team))):
        return {}
    found = metrics(payload)
    value = payload.get("agent_state")
    state = "idle" if value == "idle" else None
    if value in ("working", "busy", "thinking", "running"):
        state = "busy"
    # Hook time has second precision. Use publication order within that second and prefer busy on a tie.
    when, hook = _hook(status, session, since, now)
    snapshot = (int(stamp), stamp)
    if hook == "reset" and when >= snapshot:
        return {}
    if hook in ("idle", "busy") and (not state or when > snapshot or (when == snapshot and hook == "busy")):
        state = hook
    if state:
        found["state"] = state
    return found


def _saved(folder, pid, birth):
    with integration_check.open_status(folder) as (team, status):
        session, start = _owner(status, pid, birth)
        found = _signals(team, status, session, max(_started_at(birth), start), time.time())
        if _shared(status, pid, session) or _owner(status, pid, birth) != (session, start):
            return {}
        return found


def with_context(probe, tmux, cfg, pane, folder):
    """Use saved signals only while the same job owns the pane. Preserve explicit input blocks."""
    def attempt(read):
        try:
            return read()
        except _BAD:
            return None
    process = attempt(lambda: _process(tmux, cfg, pane)) if pane else None
    seen = dict(probe(tmux, cfg, pane))
    blocked = seen.pop("_blocked", False) or seen.get("dialog") or seen["state"] == "waiting"
    if process and seen["state"] != "gone":
        found = attempt(lambda: _saved(folder(), *process[0]))
        if found and attempt(lambda: _process(tmux, cfg, pane)) == process:
            if blocked:
                found.pop("state", None)
            if "model" in found and found["model"] != seen.get("model"):
                seen.pop("effort", None)
            return {**seen, **found}
    return seen
