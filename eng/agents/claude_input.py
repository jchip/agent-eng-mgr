"""Restore the hidden composer of a pinned, idle Claude transcript."""
from dataclasses import dataclass
import re
import subprocess
import time

from domain.values import FixedLine
from . import terminal_input
from .session_delivery import _target


_FOOTER = "Showing detailed transcript · ctrl+o to toggle"
_CONTROL = re.compile(r"\besc to (?:cancel|interrupt)\b|^\s*❯\s+[1-9][0-9]*[.)]\s|"
                      r"^\s*(?:Do you want to proceed|Would you like to proceed)\?", re.I)
_WORK = r"[1-9][0-9]* (?:shells?|background (?:shells?|commands?|tasks?|jobs?|terminals?))\b"
# Below the composer is only Claude's own status. Above it, the status line of a turn can look like prose or a list.
_BACKGROUND = re.compile(rf"\b{_WORK}|\btimer running\b", re.I)
_TURN_STATUS = re.compile(rf"\s*(?:[·✢✳✶✻✽]\s+(?:[^·]+·\s+)*)?(?:{_WORK}(?: still)? running|timer running)\s*(?:·.*)?", re.I)
_RULE = re.compile(r"─{10,}")
_FIELDS = ("pid", "start_time", "pane_id", "pane_pid", "session_id", "window_id", "pane_width",
           "pane_in_mode", "pane_dead", "pane_current_command", "cursor_y", "cursor_x")


@dataclass(frozen=True)
class Capture:
    fields: tuple
    rows: tuple

    @classmethod
    def read(cls, term, pane, pin):
        try:
            got = term.snapshot(pane, _FIELDS)
        except (OSError, subprocess.SubprocessError):
            return None
        fields, screen = got or ([], "")
        if (len(fields) != len(_FIELDS) or fields[:2] != pin or fields[2] != pane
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

    def reset_blocked(self):
        y = int(self.fields[-2])
        top = next((i for i in range(min(y, len(self.rows)) - 1, -1, -1) if _RULE.search(self.rows[i])), y)
        return (self.blocked() or any(_BACKGROUND.search(row) for row in self.rows[y + 1:])
                or any(_TURN_STATUS.fullmatch(row) for row in self.rows[max(0, top - 3):top]))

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


def checkpoint(io, tmux, /, cfg, pane, line, before_enter, seen, folder=None):
    """Paste and submit using the same verified Claude process and terminal frame."""
    if type(line) is not FixedLine:
        raise TypeError("expected a fixed line")
    pin = seen["pin"][0]
    term = terminal_input.driver(cfg, tmux)
    read = lambda: Capture.read(term, pane, pin)
    first = read()
    if not first or first.reset_blocked() or io.composer(cfg, pane) != "" or not _checkpoint_idle(io, cfg, pane, seen, folder):
        return "no input line is to be seen"
    if read() != first or not term.send(pane, line, zip(_FIELDS, first.fields)):
        return "could not type the line"
    until = time.monotonic() + 3
    while time.monotonic() < until:
        current = read()
        if not current or current.identity != first.identity or current.reset_blocked():
            break
        if io.composer(cfg, pane) == "".join(line.split()):
            if read() != current:
                continue  # The composer became visible between captures.
            before_enter()
            if _checkpoint_idle(io, cfg, pane, seen, folder) and read() == current and term.send(pane, None, zip(_FIELDS, current.fields)):
                return None
            break
        time.sleep(0.05)
    return "the typed line doesn't stand there as it should"


def _checkpoint_idle(io, cfg, pane, seen, folder):
    from .claude_probe import _hook_state

    found = io.registration(pane, io.seats(cfg))
    pid = seen["_model_identity"][0]
    if not found or found.get("sessionId") != seen["session"] or found.get("pid") != pid or not _foreground(pid):
        return False
    work = _hook_state(found, folder, pane, seen["_model_identity"]) if folder else None
    return found.get("status") == "idle" and (not work or work[0] != "busy")


def restore(io, tmux, /, cfg, pane, seen, pin, claim):
    """Return a recheck for a recovered composer, False on refusal, or None for other screens."""
    try:
        return _restore(io, tmux, cfg, pane, seen, pin, claim)
    except (IndexError, ValueError, OSError, subprocess.SubprocessError):
        return False


def _restore(io, tmux, cfg, pane, seen, pin, claim):
    if seen.get("state") != "idle" or seen.get("_continuation") or not (saved := pin()):
        return None
    term = terminal_input.driver(cfg, tmux)
    read = lambda: Capture.read(term, pane, saved)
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
    if not term.send(pane, "C-o", zip(_FIELDS, first.fields)):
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
