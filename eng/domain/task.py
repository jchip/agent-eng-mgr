"""The state changes a report or an edit may make, independent of storage."""
from dataclasses import dataclass
from typing import Optional

from .clock import wait_time
from .errors import No
from .values import ReportKind, TaskState

REPORTS = ("GREEN", "DONE", "RED", "QUESTION", "GO", "NOGO")
_DEPENDENCY_LABELS = ("depends on task ", "depends on tasks ")


def dependency_reason(tasks):
    label = _DEPENDENCY_LABELS[0] if len(tasks) == 1 else _DEPENDENCY_LABELS[1]
    return label + ", ".join(map(str, tasks))


def is_dependency_reason(reason):
    return reason.startswith(_DEPENDENCY_LABELS)


def review_status(t):
    if t["resolution"]:
        return "NO GO closed: " + t["resolution"]
    return f"repair in task {t['repair']}" if t["repair"] else "NO GO needs the lead"


def report_text(text, *, attachment=True):
    line = " ".join(text.split())
    if not line or len(line) > 300:
        hint = ". Put more into a file and pass it with --file FILE" if attachment else ""
        raise No("the line is empty or over 300 characters" + hint)
    return line


@dataclass(frozen=True)
class Report:
    kind: ReportKind
    line: str
    file: str
    keep: bool = False
    escalate: bool = False

    @classmethod
    def submitted(cls, state, text, file, keep, escalate, no_compact=False):
        if state not in REPORTS:
            raise No(f"the state is one of {', '.join(REPORTS)}")
        if keep and state != "RED":
            raise No("--keep is only for RED")
        if escalate and state != "NOGO":
            raise No("--escalate is only for NOGO")
        if no_compact and (keep or state not in ("QUESTION", "RED")):
            raise No("--no-compact is only for a wait: QUESTION, or RED without --keep")
        return cls(ReportKind(state), report_text(text), file, keep, escalate)


@dataclass(frozen=True)
class ReportOutcome:
    stored: str
    target: Optional[TaskState]
    wait: Optional[str]
    offer_next: bool


@dataclass(frozen=True)
class Task:
    id: int
    state: TaskState
    member: Optional[str]
    hold: str
    look: bool
    standalone: bool = False

    @classmethod
    def from_record(cls, row, linked=False):
        look = row["kind"] == "look"
        return cls(row["id"], TaskState(row["state"]), row["member"], row["hold"], look or linked, look and not linked)

    def start(self, who, now, minutes):
        if self.state != TaskState.READY or self.hold:
            raise No(f"task {self.id} is {self.state.value}")
        return dict(state="RUNNING", member=who, due=now + minutes * 60 if minutes else None)

    def report(self, report, who, owner):
        kind = report.kind
        if self.state == "NOGO":
            raise No(f"task {self.id} already has a NO GO verdict. The lead can resolve it")
        if self.look and kind == "DONE":
            raise No("a look task takes GO or NOGO, not DONE")
        if not self.look and kind in ("GO", "NOGO"):
            raise No(f"{kind.value} is only for a look task")
        if report.keep and self.look:
            raise No("--keep is not for a look task")
        if kind in ("DONE", "RED", "GO", "NOGO") and not report.file:
            raise No(f"{kind.value} needs --file with a report")
        if self.member not in (None, who):
            raise No(f"task {self.id} belongs to {owner}")
        if self.state == "READY" or not self.member:
            raise No(f"task {self.id} was not started: aem next")
        ended = not self.state.is_open()
        if report.keep and (ended or (not self.hold and self.state != "RUNNING")):
            raise No(f"task {self.id} is {self.state.value}, not RUNNING")
        wait = wait_time(report.line) if kind == "QUESTION" and self.state == "RUNNING" else None
        stored = ReportKind.WAIT if wait else ReportKind.RED_KEEP if report.keep else kind
        target = None if ended or self.hold else stored.target_state()
        if target and self.standalone and kind == "NOGO":
            target = TaskState.NOGO
        if self.state == "RED" and kind == "QUESTION":
            target = TaskState.RED
        more = not report.keep and (kind in ("DONE", "GO") or (kind == "QUESTION" and not ended)
                                    or (kind in ("RED", "NOGO") and self.look and not ended and not self.hold))
        return ReportOutcome(stored.value, target, wait, more)

    def check_edit(self, state, owner, waits, machines):
        if self.state == "RUNNING" and state == "READY":
            raise No(f"it runs with {owner}. First --hold WHY")
        if not self.state.is_open() and state == "WAITS":
            raise No(f"task {self.id} is {self.state.value}")
        if state == "DROPPED":
            if waits:
                raise No(f"task {', '.join(map(str, waits))} waits for it. Change or drop that first")
            if machines:
                raise No(f"it still holds {', '.join(machines)}: aem free")
