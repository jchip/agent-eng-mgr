"""Verify a borrowed lead without giving startup ownership of its process."""
import os

from agents import agy_owner, codex_layout
from domain.errors import No


def records(state):
    borrowed = state.get("borrowed", {})
    if (not isinstance(borrowed, dict) or borrowed.keys() & state.get("panes", {}).keys()
            or any(not isinstance(record, dict) for record in borrowed.values())):
        raise No("cannot verify borrowed lead records")
    return borrowed


def verified(launch, cfg, state, who, pane, rows):
    record = records(state).get(who)
    if not record or who not in cfg["meta"]["lead"]:
        return False
    matches = [row for row in rows if row[4] == pane]
    return (len(matches) == 1 and sum(row[3] == matches[0][3] for row in rows) == 1
            and launch.same_session(cfg, state, matches[0]) and launch.identity(matches[0]) == record)


def returned_shell(launch, cfg, state, who, pane):
    parent = state.get("panes", {}).get(who, {}).get("shell")
    row = launch._slot(cfg, state, who, pane)
    if (row and parent and launch.identity(row) == parent
            and launch.shell.foreground(parent["pid"], alone=True) == parent["pid"]):
        return row


def ancestry(root, team, terminal):
    """The caller really descends from the pane process and its lineage has no other identity."""
    pid, path = os.getpid(), []
    try:
        for _ in range(50):
            if pid <= 1:
                break
            path.append(pid)
            _, parent = agy_owner.process(pid)
            if pid == root:
                break
            pid = parent
        if not path or path[-1] != root:
            raise No(f"the command did not come from the {terminal} caller pane")
        for at in path:
            _, env = codex_layout._invocation(at)
            for entry in env:
                key, _, value = os.fsdecode(entry).partition("=")
                if key == "ENG_MEMBER" and value:
                    raise No("the caller has a member identity")
                if key == "ENG_DIR" and value and os.path.realpath(value) != team:
                    raise No("the caller belongs to a different team")
    except (OSError, ValueError, IndexError) as exc:
        raise No(f"cannot verify the {terminal} caller's process ancestry") from exc


def recover(state, here, pin, configured_socket):
    """Discard numeric pane hints across server generations, including on a retry after a partial start."""
    old = state.get("session")
    if state and (not isinstance(old, list) or len(old) != 3 or not all(isinstance(i, str) for i in old)):
        raise No("cannot verify the recorded terminal session")
    changed = bool(state and old[:2] != here[:2])
    stale = changed or bool(pin and pin != here[:2]) or bool(state.get("recovering") and pin != here[:2])
    if stale and not (configured_socket or state.get("server")):
        raise No("cannot verify the previous terminal endpoint")
    return stale, changed
