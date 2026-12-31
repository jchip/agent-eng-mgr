"""Pair a main Codex hook with the process that ran it for status display."""

import fcntl
from functools import partial
import json
import os
import re
import subprocess
import time

from agents import agy_owner, codex_input, integration_check, statusline
from agents.claude_probe import process_started, process_started_at
from domain.errors import No


_BAD = (*integration_check._BAD, No, OverflowError, StopIteration, subprocess.SubprocessError)
_STATES = {"UserPromptSubmit": "busy", "Stop": "idle"}


def _native(pid):
    return codex_input._NATIVE.fullmatch(os.path.basename(codex_input._executable(pid)))


def _parent():
    pid = os.getppid()
    name, parent = agy_owner.process(pid)
    if name in agy_owner.SHELLS:
        pid = parent
        agy_owner.process(pid)  # Verify that the grandparent belongs to this user.
    return pid if _native(pid) else None


def owner():
    """The native Codex parent of the hook, directly or through one shell."""
    pid = _parent()
    birth = process_started(pid) if pid else None
    if birth and _parent() == pid and process_started(pid) == birth:
        return pid, birth
    return None


def _filename(pid):
    return f"codex-{pid}.owner.json"


def _publish(identity, record, directory, name, data):
    # Serialize this process's updates so a slow hook cannot overwrite a newer event.
    fcntl.flock(directory, fcntl.LOCK_EX)
    try:
        if owner() != identity:
            return
        try:
            previous, _ = integration_check._read(directory, name, 0, time.time())
        except FileNotFoundError:
            previous = {}
        if previous.get("birth") == record["birth"]:
            old, new = previous["event"], record["event"]
            if previous["when"] >= record["when"]:
                return
            if new["event"] != "SessionStart" and old["session_id"] != new["session_id"]:
                return
            if (old["event"] == "UserPromptSubmit" and new["event"] == "Stop"
                    and old.get("turn_id") and new.get("turn_id") and old["turn_id"] != new["turn_id"]):
                return
        statusline.save_snapshot(directory, name, data)
    finally:
        fcntl.flock(directory, fcntl.LOCK_UN)


def capture(project, event, when):
    if re.fullmatch(codex_input.THREAD_ID, event["session_id"]) and (identity := owner()):
        pid, birth = identity
        record = {"birth": birth, "when": when, "event": {**event, "at": when // 10**9}}
        statusline.save_for_project(project, _filename(pid), json.dumps(record).encode(),
                                    publish=partial(_publish, identity, record))


def _foreground(tmux, cfg, pane):
    fields = tmux(cfg, "display-message", "-p", "-t", pane,
                  "#{pid} #{start_time} #{pane_pid} #{pane_dead} #{pane_tty}").split()
    _, _, root, dead, device = fields
    root = int(root)
    if dead != "0" or root <= 0 or not device.startswith("/dev/") or not (root_birth := process_started(root)):
        raise ValueError("no live pane process")
    table = codex_input.process_table(
        lambda *args: subprocess.run(args, capture_output=True, text=True, check=True, timeout=10).stdout)
    tty = device.removeprefix("/dev/")
    _, group, foreground, at = table[root]
    if at != tty or min(group, foreground) <= 0:
        raise ValueError("no foreground job on the pane terminal")
    job = {pid for pid, (_, pgid, _, term) in table.items() if pgid == foreground and term == tty}
    if any(table[pid][2] != foreground or agy_owner.process(pid)[1] != table[pid][0] for pid in job):
        raise ValueError("foreground job changed")
    [pid] = [member for member in job if _native(member)]
    chain = tuple(codex_input._ancestors(pid, table))
    chain = chain[:chain.index(root) + 1]
    if ((pid != root and (group == foreground or agy_owner.process(root)[0] not in agy_owner.SHELLS))
            or any(table[step][2:] != (foreground, tty) for step in chain)
            or any(pid not in codex_input._ancestors(other, table) for other in job.difference(chain))
            or not (birth := process_started(pid))):
        raise ValueError("unverified foreground Codex")
    return (pid, birth), (fields, root_birth, tuple((step, table[step]) for step in chain))


def _read(status, identity):
    from agents.codex_snapshot import MAX_AGE

    pid, birth = identity
    born, now = process_started_at(birth), time.time()
    record, mtime = integration_check._read(status, _filename(pid), max(born, now - MAX_AGE), now)
    if record.keys() != {"birth", "when", "event"} or record["birth"] != birth or type(record["when"]) is not int:
        raise ValueError("invalid Codex owner record")
    event, when = record["event"], record["when"]
    thread = event["session_id"]
    if (not re.fullmatch(codex_input.THREAD_ID, thread) or when // 10**9 != event["at"]
            or not max(born, now - MAX_AGE) <= when / 10**9 <= mtime
            or not integration_check._event("codex", thread, event, born, mtime)):
        raise ValueError("invalid Codex hook event")
    return record, mtime


def _superseded(status, record, stamp):
    """An unpaired event can block a stale reading but cannot establish activity."""
    thread = record["event"]["session_id"]
    try:
        data, mtime = integration_check._read(status, f"codex-{thread}.event.json", 0, time.time())
    except FileNotFoundError:
        return False
    event = integration_check._event("codex", thread, data, 0, mtime)
    return bool(event and event[:2] > (record["event"]["at"], stamp))


def observed(tmux, cfg, pane, folder, below, *, allow_stop, same_screen):
    """Report activity while the same process, screen and hook record are still current."""
    try:
        team = folder() if callable(folder) else folder
        if not team:
            return {}
        with integration_check.open_status(team) as (_, status):
            foreground = _foreground(tmux, cfg, pane)
            record, stamp = _read(status, foreground[0])
            event = record["event"]
            state = _STATES.get(event["event"])
            if not state or (state == "idle" and not allow_stop):
                return {}
            if set(re.findall(codex_input.THREAD_ID, below)) - {event["session_id"]}:
                return {}
            if (not same_screen() or _foreground(tmux, cfg, pane) != foreground
                    or _read(status, foreground[0]) != (record, stamp) or _superseded(status, record, stamp)):
                return {}
            return {"hook_state": state, "hook_since": record["when"] / 10**9}
    except _BAD:
        return {}
