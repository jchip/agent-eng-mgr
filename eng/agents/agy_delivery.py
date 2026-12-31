"""Proofs for a fixed agy command on one pinned tmux pane."""
from dataclasses import dataclass
import re
import time

from . import agy
from .agy_hint import plain_capture
from .guard import InputLineGuard


_FIELDS = ("pid", "start_time", "pane_id", "pane_pid", "session_id", "window_id", "cursor_y", "cursor_x",
           "pane_width", "pane_in_mode", "pane_dead", "pane_current_command")
POSITION = " ".join(f"#{{{field}}}" for field in _FIELDS)
_HINT = re.compile(r" *\? for shortcuts {2,}(?=\S)", re.I)
_SELECTED = re.compile(r" *[>❯›] (/clear|/compact)(?: +([A-Za-z ]+)\.?)?")
_LABELS = {
    "/clear": {"clear conversation", "clear chat", "reset chat", "start a new chat", "clear conversation history"},
    "/compact": {"compact conversation", "compact chat", "summarize conversation", "summarize chat"},
}


@dataclass(frozen=True)
class Capture:
    identity: tuple
    y: int
    x: int
    width: int
    screen: str
    styled: str = ""

    @classmethod
    def read(cls, tmux, cfg, pane, pin):
        data = tmux(cfg, "display-message", "-p", "-t", pane, POSITION, ";", "capture-pane", "-p", "-e", "-t", pane)
        where, _, screen = (data or "").partition("\n")
        fields = where.split()
        if (len(fields) != 12 or fields[:2] != pin or fields[2] != pane or not fields[3].isdigit()
                or not re.fullmatch(r"\$[0-9]+", fields[4]) or not re.fullmatch(r"@[0-9]+", fields[5])
                or fields[9:] != ["0", "0", "agy"]):
            raise ValueError("pinned agy foreground unavailable")
        return cls(tuple(fields[:6]), *map(int, fields[6:9]), plain_capture(screen).rstrip("\n"), screen)

    def survey(self):
        return agy.active_survey(agy.screen_rows(self.screen)[self.y + 2:])

    def idle(self, *, allow_survey=False):
        status = agy.observe(self.screen, self.y, self.x, 0, styled=self.styled)
        rows = self.screen.split("\n")
        if (status.get("state") != "idle" or not status.get("model") or not _HINT.match(rows[self.y + 2])
                or (not allow_survey and self.survey())):
            raise ValueError("no default idle agy prompt")
        return status

    def input_text(self, original):
        self.check_target(original)
        try:
            self.idle()
        except ValueError:
            frame = agy._frame(self.screen.split("\n"), self.y, self.x, pane_width=self.width)
            if frame is None:
                return None
            draft = "".join(frame[2])[1:]
            return "".join(draft.split()) or None
        return ""

    def check_target(self, original):
        if (self.identity, self.width) != (original.identity, original.width):
            raise ValueError("agy target changed")

    def check_echo(self, original, line):
        self.check_target(original)
        rows = self.screen.split("\n")
        # The drawn rules can be narrower than the pane after a resize.
        # Check the echo cursor against the pane itself and the complete draft.
        frame = agy._frame(rows, self.y, self.x, pane_width=self.width)
        if not frame:
            raise ValueError("agy input frame missing")
        top, _, draft, footer = frame
        if (self.y != top + len(draft) or self.x != agy.cells(rows[self.y])
                or not draft[0].startswith("> ") or any(not row.startswith("  ") for row in draft[1:])
                or "".join(row[2:] for row in draft) != line):
            raise ValueError("agy draft changed")
        old = original.screen.split("\n")
        if (rows[top] != old[original.y - 1] or rows[self.y + 1] != old[original.y + 1]
                or rows[:top] != old[max(0, original.y - 1 - top):original.y - 1]):
            raise ValueError("agy surroundings changed")
        expected = old[original.y + 2:]
        if line in _LABELS:
            if (line == "/clear" and draft == ["> /clear"] and len(expected) == 1
                    and agy.cells(expected[0]) == self.width and not expected[0].endswith(" ")
                    and (hint := _HINT.match(expected[0]))):
                cancel = "esc to cancel".ljust(hint.end()) + expected[0][hint.end():]
                if footer == ["> /clear  Clear conversation and start a new one", "",
                              "  ↑/↓ Navigate · enter Select · tab Complete", cancel]:
                    return
            selected = _SELECTED.fullmatch(footer[0]) if footer else None
            if (not selected or selected[1] != line
                    or (selected[2] and selected[2].lower() not in _LABELS[line])
                    or footer[1:] not in ([], expected)):
                raise ValueError("no unique matching slash command")
            return
        hint = _HINT.match(expected[0])
        bare = " " * hint.end() + expected[0][hint.end():]
        if self.width == agy.cells(expected[0]) and footer == [bare, *expected[1:]]:
            return
        if footer != expected:
            raise ValueError("agy footer changed")

    def welcome(self):
        """Recognize only the native startup screen, without a prior capture."""
        rows = self.screen.split("\n")
        if len(rows) != 11 or self.y != 8 or rows[8] not in (">", "> "):
            return False
        try:
            status = self.idle()
        except ValueError:
            return False
        model, effort = status["model"], status.get("effort")
        if not effort:
            return False
        label = f"auto · {model} · {effort}"
        return bool(rows[0] == rows[6] == ""
                    and re.fullmatch(r"      ▄▀▀▄        Antigravity CLI [0-9]+\.[0-9]+\.[0-9]+", rows[1])
                    and re.fullmatch(r"     ▀▀▀▀▀▀       \S+ \([^\s()]+(?: [^\s()]+)*\)", rows[2])
                    and rows[3] == f"    ▀▀▀▀▀▀▀▀      {model} ({effort.capitalize()})"
                    and re.fullmatch(r"   ▄▀▀    ▀▀▄     ~?/\S+", rows[4])
                    and rows[5] == "  ▄▀▀      ▀▀▄"
                    and rows[7] == rows[9] == "─" * self.width
                    and rows[10] == "? for shortcuts".ljust(self.width - agy.cells(label)) + label)

    def fresh_chat(self, original):
        if (self.identity, self.width) != (original.identity, original.width):
            raise ValueError("agy target changed after clear")
        rows = self.screen.split("\n")
        history = [s.strip() for s in rows[:self.y - 1] if s.strip()]
        if history not in (["New chat"], ["New conversation"]) and not self.welcome():
            return False
        old = [s.strip() for s in original.screen.split("\n")[:original.y - 1] if s.strip()]
        if history == old or not re.fullmatch(r"─+(?: *ctx 0% *─*)?", rows[self.y + 1], re.I):
            return False
        return self.idle() == original.idle()


def dismiss_survey(original, read, verify, send):
    original.idle(allow_survey=True)
    if not original.survey():
        return original
    verify()
    fields = (*original.identity, str(original.y), str(original.x), str(original.width), "0", "0", "agy")
    if read() != original or not InputLineGuard.skip_agy_survey(original.identity[2], zip(_FIELDS, fields), send):
        raise ValueError("agy survey target changed")
    until = time.monotonic() + 3
    while time.monotonic() < until:
        time.sleep(0.1)
        current = read()
        current.check_target(original)
        if not current.survey():
            current.idle()
            return current
        current.idle(allow_survey=True)
    raise ValueError("agy survey did not close")


def cleared(read, original, verify):
    """Do not retry Enter. Require the same fresh chat on two successive reads."""
    until = time.monotonic() + 3
    while time.monotonic() < until:
        time.sleep(0.1)
        if read().fresh_chat(original):
            verify()
            return read().fresh_chat(original)
    return False
