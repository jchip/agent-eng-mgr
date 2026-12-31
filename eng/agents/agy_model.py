"""Read the model from the current agy foreground session."""
import os
import re
import subprocess

from agents import agy, terminal_read
from agents.agy_delivery import Capture
from agents.agy_hint import plain_capture
from agents.claude_probe import process_started


def _foreground(pane_pid):
    answer = subprocess.run(["ps", "-p", pane_pid, "-o", "tpgid="], check=True,
                            capture_output=True, text=True, timeout=2).stdout.strip()
    if answer.isascii() and answer.isdecimal() and int(answer) > 0:
        if birth := process_started(int(answer)):
            return [answer, *birth]


def _backend_reading(tmux, cfg, pane, server):
    row = terminal_read.pane_row(tmux, cfg, pane)
    if not row:
        return None
    pid = row.get("pane_pid", "")
    if not pid.isascii() or not pid.isdecimal() or not (before := _foreground(pid)):
        return None
    styled = terminal_read.capture(tmux, cfg, pane, styled=True)
    row = terminal_read.pane_row(tmux, cfg, pane)
    if (not row or styled is None or [row.get("pid"), row.get("start_time")] != server
            or row.get("pane_id") != pane or row.get("pane_pid") != pid
            or not re.fullmatch(r"\$[0-9]+", row.get("session_id", ""))
            or not re.fullmatch(r"@[0-9]+", row.get("window_id", ""))
            or row.get("pane_dead") != "0" or row.get("pane_in_mode", "") not in ("", "0")
            or os.path.basename(row.get("pane_current_command", "")) != "agy"
            or _foreground(pid) != before):
        return None
    plain = plain_capture(styled).rstrip("\n")
    y = terminal_read.parse_int(row.get("cursor_y", ""))
    x = terminal_read.parse_int(row.get("cursor_x", ""))
    if y is None or x is None:
        found = agy._unique_native_prompt(tmux, cfg, pane, plain, None, painted=styled)
        if not found:
            return None
        y, x, _ = found
    seen = agy.observe(plain, y, x, 0, styled=styled)
    return {"session": [row["pid"], row["start_time"], pane, *before],
            "model": seen.get("model"), "effort": seen.get("effort")}


def reading(tmux, /, cfg, pane, server):
    """Bind a native screen reading to the same foreground job on a pinned server."""
    try:
        if not terminal_read.uses_tmux(tmux, cfg):
            return _backend_reading(tmux, cfg, pane, server)
        pid = terminal_read.legacy_pane_pid(tmux, cfg, pane)
        if not pid.isascii() or not pid.isdecimal() or not (before := _foreground(pid)):
            return None
        frame = Capture.read(tmux, cfg, pane, server)
        if frame.identity[3] != pid or _foreground(pid) != before:
            return None
        seen = agy.observe(frame.screen, frame.y, frame.x, 0, styled=frame.styled)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return {"session": [*frame.identity[:3], *before], "model": seen.get("model"), "effort": seen.get("effort")}
