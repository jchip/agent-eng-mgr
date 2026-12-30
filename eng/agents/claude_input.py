"""Restore the hidden composer of a pinned, idle Claude transcript."""
from dataclasses import dataclass
from functools import partial
import re
import subprocess
import time

from .guard import InputLineGuard
from .session_delivery import _target


_FOOTER = "Showing detailed transcript · ctrl+o to toggle"
_CONTROL = re.compile(r"\besc to (?:cancel|interrupt)\b|^\s*❯\s+[1-9][0-9]*[.)]\s|"
                      r"^\s*(?:Do you want to proceed|Would you like to proceed)\?", re.I)
_RULE = re.compile(r"─{10,}")
_FIELDS = ("pid", "start_time", "pane_id", "pane_pid", "session_id", "window_id", "pane_width",
           "pane_in_mode", "pane_dead", "pane_current_command", "cursor_y", "cursor_x")
_POSITION = " ".join(f"#{{{field}}}" for field in _FIELDS)


@dataclass(frozen=True)
class Capture:
    fields: tuple
    rows: tuple

    @classmethod
    def read(cls, send, pane, pin):
        try:
            got = send("display-message", "-p", "-t", pane, _POSITION, ";", "capture-pane", "-p", "-t", pane)
        except (OSError, subprocess.SubprocessError):
            return None
        header, sep, screen = (got or "").partition("\n")
        fields = header.split()
        if (not sep or len(fields) != len(_FIELDS) or fields[:2] != pin or fields[2] != pane
                or fields[7:9] != ["0", "0"] or not all(field.isdigit() for field in fields[-2:])):
            return None
        rows = screen.split("\n")
        while rows and not rows[-1].strip():
            rows.pop()
        return cls(tuple(fields), tuple(rows))

    @property
    def identity(self):
        return self.fields[:-2]

    def blocked(self):
        return any(_CONTROL.search(row) for row in self.rows)

    def detailed(self):
        if not self.rows or self.rows[-1].lstrip(" ") != _FOOTER or self.blocked():
            return False
        y = int(self.fields[-2])
        if y not in (len(self.rows) - 1, len(self.rows)):
            return False
        # A real composer may be visible even if the cursor is parked elsewhere.
        return not any(self.rows[i + 1].lstrip(" ").startswith("❯") and _RULE.fullmatch(row)
                       and any(_RULE.fullmatch(tail) for tail in self.rows[i + 2:])
                       for i, row in enumerate(self.rows[:-2]))


def _foreground(pid):
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "pgid=,tpgid="], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return False
    fields = result.stdout.split()
    return result.returncode == 0 and len(fields) == 2 and fields[0] == fields[1] and fields[0].isdigit() and fields[0] != "0"


def restore(io, tmux, /, cfg, pane, seen, pin, claim):
    """Return a recheck for a recovered composer, False on refusal, or None for other screens."""
    try:
        return _restore(io, tmux, cfg, pane, seen, pin, claim)
    except (IndexError, ValueError, OSError, subprocess.SubprocessError):
        return False


def _restore(io, tmux, cfg, pane, seen, pin, claim):
    if seen.get("state") != "idle" or seen.get("_continuation") or not (saved := pin()):
        return None
    send = partial(tmux, cfg)
    read = partial(Capture.read, send, pane, saved)
    first = read()
    if not first or not first.detailed() or io.composer(cfg, pane) is not None:
        return None
    found, target = _target(io, cfg, pane)
    if (not target or target[1] != saved or found.get("_continuation") is not None
            or found.get("status") != "idle" or found.get("sessionId") != seen.get("session")
            or (found.get("statusUpdatedAt") or 0) / 1000 != (seen.get("since") or 0)
            or bool(found.get("messagingSocketPath")) != bool(seen.get("message_channel"))):
        return False

    def same_session():
        return pin() == saved and _target(io, cfg, pane)[1] == target and _foreground(found["pid"])

    def still_pinned():
        current = read()
        return current and current.identity == first.identity and not current.blocked() and same_session()

    if not same_session() or read() != first or not claim():
        return False
    if not InputLineGuard.restore_claude_composer(pane, zip(_FIELDS, first.fields), send):
        return False
    until = time.monotonic() + 3
    while time.monotonic() < until:
        time.sleep(0.1)
        current = read()
        if not current or current.identity != first.identity or current.blocked():
            return False
        if current.detailed():
            continue
        if io.composer(cfg, pane) == "" and still_pinned():
            return still_pinned
        return False
    return False
