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
_APPROVAL = re.compile(r"requesting permission for:.*|run this command\?|grant requested permission\?|"
                       r"press enter to confirm or esc to cancel", re.I)
_PAUSE = 0.25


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

    def check_target(self, original):
        if (self.identity, self.width) != (original.identity, original.width):
            raise ValueError("agy target changed")

    def gate(self, *, cursor=True):
        """What tmux itself must still see when it sends a key. Typed text moves the cursor."""
        values = (*self.identity, str(self.y), str(self.x), str(self.width), "0", "0", "agy")
        return [(key, value) for key, value in zip(_FIELDS, values) if cursor or key not in ("cursor_y", "cursor_x")]

    def approval(self, original):
        """An approval opened since the original screen. Enter would answer it. An old one in the history does not count."""
        old, new = (sum(bool(_APPROVAL.fullmatch(row.strip())) for row in capture.screen.split("\n")) for capture in (original, self))
        return new > old or "dialog" in agy.observe(self.screen, self.y, self.x, 0)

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
    if read() != original or not InputLineGuard.skip_agy_survey(original.identity[2], original.gate(), send):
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


def settle(read):
    """Wait until agy has drawn the text, whatever it draws: two equal reads, or three seconds on a moving screen.
    An Enter in the same burst as the text would count as a pasted line break."""
    until, last = time.monotonic() + 3, None
    while time.monotonic() < until:
        time.sleep(_PAUSE)
        if (current := read()) == last:
            return
        last = current


def cleared(read, original, verify):
    """Do not retry Enter. Require the same fresh chat on two successive reads."""
    until = time.monotonic() + 3
    while time.monotonic() < until:
        time.sleep(0.1)
        if read().fresh_chat(original):
            verify()
            return read().fresh_chat(original)
    return False
