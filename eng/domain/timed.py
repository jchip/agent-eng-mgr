"""One-shot and repeating triggers use wall time, including after downtime."""
import re
from dataclasses import dataclass
from typing import Optional

from .clock import ClockTime
from .errors import ValidationError


def duration(text):
    match = re.fullmatch(r"([0-9]{1,8})([smhd])", text)
    if not match or not int(match[1]):
        raise ValidationError("use a positive duration such as 30s, 5m, 2h or 1d")
    seconds = int(match[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]
    if seconds > 365 * 86400:
        raise ValidationError("duration exceeds one year")
    return seconds


@dataclass(frozen=True)
class Trigger:
    kind: str
    value: str
    until: Optional[float] = None
    max_runs: Optional[int] = None

    def __post_init__(self):
        if self.max_runs is not None and self.max_runs < 1:
            raise ValidationError("--max-runs must be positive")
        if self.kind not in ("now", "at", "in", "every", "daily"):
            raise ValidationError("unknown trigger")

    def next_after(self, now, due=None, count=0):
        if self.max_runs is not None and count >= self.max_runs:
            return None
        if count and self.kind not in ("daily", "every"):
            return None
        if self.kind in ("at", "daily"):
            at = ClockTime.parse(self.value).next_after(now)
        elif self.kind == "every":
            interval = duration(self.value)
            base = now if due is None else due
            at = base + (max(0, (now - base) // interval) + 1) * interval
        elif self.kind == "in":
            at = now + duration(self.value)
        else:
            at = now
        return at if self.until is None or at <= self.until else None
