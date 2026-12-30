"""Session boundaries and evidence of work, independent of observation and storage."""
from dataclasses import dataclass, replace
from enum import Enum
from typing import Optional

START_JITTER = 2
WORKED = 64


class Freshness(Enum):
    UNKNOWN = None
    FRESH = True
    USED = False


@dataclass(frozen=True)
class Reading:
    now: float
    session: Optional[str] = None
    agent: Optional[str] = None
    started: Optional[float] = None
    prompt: Optional[bool] = None


@dataclass(frozen=True)
class SessionEvidence:
    """Work between floor and start cannot be attributed to the new session with certainty."""
    session: Optional[str] = None
    agent: Optional[str] = None
    start: Optional[float] = None
    floor: float = 0
    known: bool = False
    seen: float = 0
    prompted: bool = False
    work: float = 0

    def _boundary(self, reading, reset, sent):
        sid, begun = reading.session, reading.started
        begun = min(begun, reading.now) if type(begun) in (int, float) else None
        if self.start is None:
            first = begun if sid and begun is not None else max(begun or 0, reset)
            return first, first, begun is not None
        if (sid and self.session and sid != self.session) or (reading.agent and reading.agent != self.agent):
            at = begun if begun is not None else sent if sent >= self.seen else None
            return (self.seen, reading.now, False) if at is None else (at, at, True)
        if sid:
            if begun is not None and not self.known:
                return begun, begun, True
        elif not self.session:
            # A start derived from process age can move slightly between readings.
            at = max(reset, begun if begun is not None and begun > self.start + START_JITTER else 0)
            if at > self.start:
                return at, at, True

    def _verdict(self, reading, work, worked):
        if self.prompted or self.session in worked or (work and work >= self.start):
            return Freshness.USED
        if work > self.floor or reading.prompt is not False or (self.session and not reading.session):
            return Freshness.UNKNOWN
        return Freshness.FRESH

    def observe(self, reading, *, latest=0, reset=0, sent=0, worked=()):
        """Return the new evidence, verdict and IDs whose work survives a switch."""
        item = self
        work = max(self.work, latest)
        remembered = tuple(worked)
        boundary = self._boundary(reading, reset, sent)
        if boundary:
            floor, start, known = boundary
            # Work on the boundary can belong to either session. Keep both IDs in that case.
            if (self.session and self.session != reading.session and self.session not in remembered
                    and work and self.start <= work <= start):
                remembered += (self.session,)
            item = SessionEvidence(floor=floor, start=start, known=known, seen=reading.now,
                                   work=self.work, agent=reading.agent)
        sid = reading.session or item.session
        item = replace(item, session=sid, seen=reading.now if sid == reading.session else item.seen,
                       prompted=item.prompted or reading.prompt is True)
        status = item._verdict(reading, work, remembered)
        if sid and status is Freshness.USED and sid not in remembered:
            remembered += (sid,)
        return item, status, remembered[-WORKED:]
