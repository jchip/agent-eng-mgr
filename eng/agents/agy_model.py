"""Read the model from the current agy foreground session."""
import subprocess

from agents import agy
from agents.agy_delivery import Capture
from agents.claude_probe import process_started


def _foreground(pane_pid):
    answer = subprocess.run(["ps", "-p", pane_pid, "-o", "tpgid="], check=True,
                            capture_output=True, text=True, timeout=2).stdout.strip()
    if answer.isascii() and answer.isdecimal() and int(answer) > 0:
        if birth := process_started(int(answer)):
            return [answer, *birth]


def reading(tmux, /, cfg, pane, server):
    """Bind a native screen reading to the same foreground job on a pinned server."""
    try:
        pid = (tmux(cfg, "display-message", "-p", "-t", pane, "#{pane_pid}") or "").strip()
        if not pid.isascii() or not pid.isdecimal() or not (before := _foreground(pid)):
            return None
        frame = Capture.read(tmux, cfg, pane, server)
        if frame.identity[3] != pid or _foreground(pid) != before:
            return None
        seen = agy.observe(frame.screen, frame.y, frame.x, 0, styled=frame.styled)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return {"session": [*frame.identity[:3], *before], "model": seen.get("model"), "effort": seen.get("effort")}
