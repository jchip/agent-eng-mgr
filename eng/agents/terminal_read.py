"""Read pane observations using the selected terminal."""
from functools import partial
import re
import subprocess

from agents import terminal
from domain.terminal import selection
from domain.values import PANE


_DIGITS = re.compile(r"0|[1-9][0-9]*")
_LINK = re.compile(r"\x1b\]8;[^;\x00-\x1f\x7f]*;([^\x00-\x1f\x7f]*)\x1b\\")       # an empty target closes the link


def uses_tmux(tmux, cfg):
    """A raw command callback is only meaningful on a tmux team."""
    return callable(tmux) and selection(cfg)[0] == "tmux"


def driver(tmux, cfg):
    """An explicit backend provides pane and capture methods. A callback supplies tmux commands."""
    from agents.tmux import Tmux

    adapter, target = selection(cfg)
    if tmux is not None and not callable(tmux):
        if adapter == "tmux" or not isinstance(tmux, Tmux):
            return tmux
    if adapter == "tmux" and callable(tmux):
        client = Tmux(target)
        client._run = partial(tmux, cfg)
        return client
    return terminal.backend(cfg)


def pane_row(tmux, cfg, pane):
    """Return the backend pane dictionary for `pane`, or None if absent."""
    if not pane or not isinstance(pane, str):
        return None
    rows = [r for r in driver(tmux, cfg).panes() or () if isinstance(r, dict) and r.get("pane_id") == pane]
    if len(rows) > 1:
        raise ValueError("ambiguous pane")
    return rows[0] if rows else None


def capture(tmux, cfg, pane, *, styled=False):
    """Capture plain or styled screen text from the selected terminal."""
    if not pane or not isinstance(pane, str):
        return None
    if uses_tmux(tmux, cfg):
        return tmux(cfg, "capture-pane", "-p", *(["-e"] if styled else []), "-t", pane)
    return driver(tmux, cfg).capture(pane, styled=styled)


def without_links(styled):
    """A styled capture without its hyperlinks, but with all their text. Terminals close each link in its own row.
    A row with an incomplete link keeps every escape, so it never equals the plain text."""
    rows = styled.split("\n")
    for i, row in enumerate(rows):
        targets = _LINK.findall(row)
        if targets and targets[0] and not targets[-1] and all(targets[n] or targets[n + 1] for n in range(len(targets) - 1)):
            rows[i] = _LINK.sub("", row)
    return "\n".join(rows)


def parse_int(value):
    """Parse a non-negative integer string, returning None when unavailable."""
    if isinstance(value, str) and _DIGITS.fullmatch(value):
        return int(value)
    return None


def pane_process(tmux, cfg, pane, *, require_live=False, require_command=False):
    """Return pane process fields from the selected terminal."""
    if uses_tmux(tmux, cfg):
        fields = ("#{pane_pid} #{pane_dead} #{pane_current_command} #{pane_tty}"
                  if require_live or require_command else "#{pane_pid} #{pane_tty}")
        parts = (tmux(cfg, "display-message", "-p", "-t", pane, fields) or "").split()
        if require_live or require_command:
            pid, dead, command, tty = parts
            return int(pid), dead, command, tty
        pid, tty = parts
        return pid, tty
    row = pane_row(tmux, cfg, pane)
    if row is None:
        raise ValueError("pane not found")
    pid = row.get("pane_pid", "")
    tty = row.get("pane_tty", "")
    if not pid or not tty:
        raise ValueError("unavailable pane process")
    if require_live or require_command:
        dead = row.get("pane_dead", "")
        command = row.get("pane_current_command", "")
        if dead == "" or (require_command and not command):
            raise ValueError("unavailable pane state")
        return int(pid), dead, command, tty
    return pid, tty


def hook_foreground_fields(tmux, cfg, pane):
    """Return [pid, start_time, pane_pid, pane_dead, pane_tty] from the selected terminal."""
    if uses_tmux(tmux, cfg):
        return (tmux(cfg, "display-message", "-p", "-t", pane,
                     "#{pid} #{start_time} #{pane_pid} #{pane_dead} #{pane_tty}") or "").split()
    row = pane_row(tmux, cfg, pane)
    if row is None:
        raise ValueError("pane not found")
    fields = [row.get("pid", ""), row.get("start_time", ""), row.get("pane_pid", ""),
              row.get("pane_dead", ""), row.get("pane_tty", "")]
    if any(not field for field in fields):
        raise ValueError("unavailable pane identity")
    return fields


def codex_pane(tmux, cfg, pane, fields_fmt):
    """Return (snapshot, y, x, mode, dead, width, history_size) or None if pane is absent."""
    if uses_tmux(tmux, cfg):
        where = tmux(cfg, "display-message", "-p", "-t", pane, fields_fmt)
        if not where:
            return None
        y, x, mode, dead, width, history = map(int, where.split())
        return where, y, x, mode, dead, width, history
    row = pane_row(tmux, cfg, pane)
    if row is None:
        return None
    dead_str = row.get("pane_dead", "")
    if dead_str == "1":
        return row, None, None, None, 1, None, None
    if dead_str != "0":
        raise ValueError("unavailable pane_dead")
    mode_str = row.get("pane_in_mode", "")
    if mode_str not in ("", "0", "1"):
        raise ValueError("invalid pane_in_mode")
    mode = parse_int(mode_str)
    y = parse_int(row.get("cursor_y", ""))
    x = parse_int(row.get("cursor_x", ""))
    width = parse_int(row.get("pane_width", ""))
    history = parse_int(row.get("history_size", ""))
    snap = (row.get("cursor_y", ""), row.get("cursor_x", ""), mode_str, dead_str,
            row.get("pane_width", ""), row.get("history_size", ""))
    return snap, y, x, mode, 0, width, history


def agy_pane(tmux, cfg, pane, position_fmt):
    """Return (snapshot, y, x, mode, dead, command, scrolled) or None if pane is absent."""
    if uses_tmux(tmux, cfg):
        where = tmux(cfg, "display-message", "-p", "-t", pane, position_fmt)
        if not where:
            return None
        position, separator, scrolled = where.rstrip("\r\n").rpartition("\t")
        y, x, mode, dead, command = (position if separator else where).split()
        return where.rstrip("\r\n"), int(y), int(x), int(mode), int(dead), command, scrolled
    row = pane_row(tmux, cfg, pane)
    if row is None:
        return None
    dead_str = row.get("pane_dead", "")
    if dead_str == "1":
        return row, None, None, None, 1, "", ""
    if dead_str != "0":
        raise ValueError("unavailable pane_dead")
    mode_str = row.get("pane_in_mode", "")
    if mode_str not in ("", "0", "1"):
        raise ValueError("invalid pane_in_mode")
    mode = parse_int(mode_str)
    y = parse_int(row.get("cursor_y", ""))
    x = parse_int(row.get("cursor_x", ""))
    command = row.get("pane_current_command", "")
    scrolled = row.get("history_size", "")
    snap = (row.get("cursor_y", ""), row.get("cursor_x", ""), mode_str, dead_str, command, scrolled)
    return snap, y, x, mode, 0, command, scrolled


def agy_styled_proof(tmux, cfg, pane, position_fmt, where):
    """Capture styled text and verify the pane position did not change during capture."""
    if uses_tmux(tmux, cfg):
        proof = tmux(cfg, "display-message", "-p", "-t", pane, position_fmt, ";", "capture-pane", "-p", "-e", "-t", pane)
        same, _, painted = (proof or "").partition("\n")
        return painted if same == where else None
    painted = capture(tmux, cfg, pane, styled=True)
    again = agy_pane(tmux, cfg, pane, position_fmt)
    return painted if painted is not None and again is not None and again[0] == where else None


def legacy_pane_pid(tmux, cfg, pane):
    """Return the selected pane root PID, or an empty string when unavailable."""
    if not uses_tmux(tmux, cfg):
        row = pane_row(tmux, cfg, pane)
        return row.get("pane_pid", "") if row else ""
    return (tmux(cfg, "display-message", "-p", "-t", pane, "#{pane_pid}") or "").strip()


def seats(tmux, cfg):
    """Map a live process PID to (pane_id, steps) using the selected terminal backend."""
    panes = {}
    for row in driver(tmux, cfg).panes() or ():
        if not isinstance(row, dict) or row.get("pane_dead") != "0":
            continue
        pane, pid = row.get("pane_id", ""), row.get("pane_pid", "")
        if PANE.fullmatch(pane) and re.fullmatch(r"[1-9][0-9]*", pid):
            panes[pid] = pane if pid not in panes else None
    ps = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=10, check=True).stdout
    parent = dict(line.split() for line in ps.splitlines())

    def seat(pid):
        pid, steps = str(pid), 0
        while pid in parent and steps < 50:
            if pid in panes:
                return (panes[pid], steps) if panes[pid] else (None, 0)
            pid, steps = parent[pid], steps + 1
        return None, 0
    return seat
