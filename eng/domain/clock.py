"""Local wall-clock values. The caller supplies the current time."""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from .errors import ValidationError


@dataclass(frozen=True, order=True)
class ClockTime:
    hour: int
    minute: int

    def __post_init__(self):
        if not 0 <= self.hour < 24 or not 0 <= self.minute < 60:
            raise ValidationError(f"not a time: {self.hour}:{self.minute:02d}")

    @classmethod
    def parse(cls, text):
        if not re.fullmatch(r"[0-9]{1,2}:[0-9]{1,2}", text):
            raise ValidationError(f"not a time: {text}")
        return cls(*map(int, text.split(":")))

    def next_after(self, now):
        today = datetime.fromtimestamp(now)
        at = today.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0, fold=0)
        return (at if at.timestamp() > now else at + timedelta(days=1)).timestamp()


@dataclass(frozen=True)
class QuietWindow:
    start: ClockTime
    end: ClockTime

    @classmethod
    def parse(cls, text):
        try:
            start, end = text.split("-")
            return cls(ClockTime.parse(start), ClockTime.parse(end))
        except ValueError:
            raise ValidationError(f"not a quiet window (use HH:MM-HH:MM): {text}") from None

    def contains(self, current):
        if self.start > self.end:
            return current >= self.start or current < self.end
        return self.start <= current < self.end


def quiet_window(text):
    if text:
        QuietWindow.parse(text)
    return text or ""


def wait_time(line):
    match = re.match(r"^WAIT\s+(\d{1,2}:\d{2})(?:\s|$)", line.strip(), re.I)
    if match:
        try:
            ClockTime.parse(match[1])
            return match[1]
        except ValidationError:
            return None


def mins(seconds):
    return f"{seconds / 60:.0f} min"
