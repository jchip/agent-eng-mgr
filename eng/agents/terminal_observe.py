"""What the core needs to know about a team's panes, whatever terminal they run in."""
import subprocess

from domain.terminal import selection
from .terminal import backend


_TARGET = ("pane_pid", "pane_dead", "pane_current_command", "pane_width")


def name(cfg):
    """The terminal's name for messages."""
    return selection(cfg)[0]


def _rows(run, cfg, fields, pane=None):
    """The panes with at least these fields. A given command runner serves tmux teams only, others use their driver."""
    if run is None or name(cfg) != "tmux":
        return [row for row in backend(cfg).panes() if pane in (None, row["pane_id"])]
    form = " ".join(f"#{{{field}}}" for field in fields)
    words = ("display-message", "-p", "-t", pane, form) if pane else ("list-panes", "-a", "-F", form)
    rows = [row.split() for row in (run(cfg, *words) or "").splitlines()]
    return [dict(zip(fields, row)) for row in rows if len(row) <= len(fields)]


def live_panes(run, cfg, server):
    """The live panes on the pinned server. Pane numbers mean nothing on another one."""
    if not server:
        return set()
    try:
        rows = _rows(run, cfg, ("pid", "start_time", "pane_id", "pane_dead"))
    except (OSError, subprocess.SubprocessError):
        return set()
    return {row["pane_id"] for row in rows if [row.get("pid"), row.get("start_time")] == server and row.get("pane_dead") == "0"}


def target(run, cfg, pane):
    """PID, command and width of a live pane, or None. The width can be unknown."""
    rows = _rows(run, cfg, _TARGET, pane)
    if len(rows) != 1 or rows[0].get("pane_dead") != "0" or not rows[0].get("pane_current_command"):
        return None
    row = rows[0]
    return row["pane_pid"], row["pane_current_command"], int(row["pane_width"]) if "pane_width" in row else None


def in_foreground(run, cfg, pane, command):
    """Whether this command runs in the live pane, outside copy mode."""
    fields = ("pane_in_mode", "pane_dead", "pane_current_command")
    return [[row.get(field) for field in fields] for row in _rows(run, cfg, fields, pane)] == [["0", "0", command]]
