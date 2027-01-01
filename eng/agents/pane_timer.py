"""Read a running timer from a screen. `Shown` is for the connector's own dashboard only, and no AEM rule reads it."""
import re
import time

from . import agy, codex
from .terminal_windows import PROMPT

_TIMER_RE = re.compile(
    r"(?:\[(\d{2}):(\d{2}):(\d{2})\]\s+)?((?:\d+\s*h\s*)?(?:\d+\s*m\s*)?(?:\d+\s*s\s*)?)timer\s+running\b",
    re.IGNORECASE,
)
_DATED = r"\[(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d\] (?:\d{1,4}h )?(?:\d{1,4}m )?(?:\d{1,4}s )?timer running"
_CODEX_LINE, _AGY_LINE = re.compile(_DATED), re.compile("  ● " + _DATED)


def timer_line(row, now):
    """None without a timer, otherwise (deadline or None if it is over, duration if no start time was shown)."""
    m = _TIMER_RE.search(row)
    if not m:
        return None
    dur_text = m.group(4) or ""
    h = int(x.group(1)) if (x := re.search(r"(\d+)\s*h", dur_text, re.I)) else 0
    mn = int(x.group(1)) if (x := re.search(r"(\d+)\s*m", dur_text, re.I)) else 0
    sec = int(x.group(1)) if (x := re.search(r"(\d+)\s*s", dur_text, re.I)) else 0
    dur = h * 3600 + mn * 60 + sec
    if dur <= 0:
        return None
    if m.group(1) is not None:
        day = time.localtime(now)
        start = time.mktime((*day[:3], int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, -1))
        if start > now + 60:
            start -= 86400
        end = start + dur
        return (end if end > now else None), None
    return now + dur, dur


def timer_reading(text, now):
    """None for an unreadable footer, otherwise (deadline, duration if no start time was shown)."""
    if not text:
        return None
    now = time.time() if now is None else now
    rows = [r.strip() for r in text.splitlines() if r.strip()]
    prompt_idx = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].startswith((">", PROMPT))), None)
    if prompt_idx is None:
        return None
    return next((found for row in reversed(rows[prompt_idx + 1:]) if (found := timer_line(row, now))), (None, None))


def _codex(rows, y, x, width):
    """The status row right above the composer. Answers start with a bullet or are indented, so they never match."""
    if not rows[y].startswith("›"):
        return None
    above = [row for row in codex.separated(rows, y, width)[max(0, y - 3):y] if row]
    if above and codex._TIP.fullmatch(above[-1]):
        above.pop()
    return [row for row in above[-1:] if _CODEX_LINE.fullmatch(row)]


def _agy(rows, y, x, width):
    """The task rows below the composer's frame."""
    frame = agy._frame(rows, y, x)
    return frame and [row for row in frame[3] if _AGY_LINE.fullmatch(row)]


class Shown:
    """The timers of one bound session. Its probe hands over each readable screen, so this costs no other look.
    Only a line with its start time counts. A duration alone would get a later end after each restart of the connector."""

    def __init__(self, agent):
        self.find = dict(codex=_codex, agy=_agy)[agent]
        self.ends, self.seen = {}, False        # {line: its deadline when first seen}. The same line never gets a later one

    def screen(self, text, y, x, width=0):
        rows = [row.rstrip(" \r") for row in text.rstrip().split("\n")]
        lines, now = self.find(rows, y, x, width) if 0 <= y < len(rows) else None, time.time()
        self.seen = lines is not None
        if self.seen:
            self.ends = {line: self.ends[line] if line in self.ends else (timer_line(line, now) or (None,))[0] or 0 for line in lines}

    def fields(self):
        """timer_end of a timer on the last screen, or last_timer_end if that screen could not be read. Forgets that screen."""
        name, self.seen = "timer_end" if self.seen else "last_timer_end", False
        end = min((end for end in self.ends.values() if end > time.time()), default=None)
        return {} if end is None else {name: end}
