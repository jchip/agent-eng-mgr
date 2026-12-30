"""A lease keeps its identity even across projects with the same task numbers."""
from dataclasses import dataclass
from typing import Optional

from .errors import ValidationError


@dataclass(frozen=True)
class Lease:
    machine: str
    team: str
    project: str
    kind: str
    number: int
    until: Optional[float]
    other_team_missing: bool = False

    def __post_init__(self):
        if self.kind not in ("task", "job") or self.number <= 0:
            raise ValidationError("invalid lease holder")

    def is_overdue(self, now, running):
        return self.until < now if self.until else not running

    def holder(self, team):
        """Preserve the public status format for local and remote tasks."""
        if self.kind == "task" and self.team == team:
            return self.number
        prefix = "job " if self.kind == "job" else ""
        suffix = ", its folder isn't there" if self.other_team_missing else ""
        return f"{prefix}{self.number} of {self.project}{suffix}"


def holder_label(holder):
    return str(holder) if str(holder).startswith("job ") else f"task {holder}"


@dataclass(frozen=True)
class Machine:
    name: str
    lease: Optional[Lease] = None
    hold: str = ""
    busy: str = ""

    def blocked(self, team, task):
        if self.lease and self.lease.holder(team) != task:
            return f"{self.name} belongs to {holder_label(self.lease.holder(team))}"
        if self.hold:
            return f"{self.name} is held {self.hold}"
        if self.busy and not self.lease:
            return f"{self.name} is busy: {self.busy}"

    @staticmethod
    def group_limit(cfg, used):
        for group, most in cfg.get("limits", {}).get("machine_groups", {}).items():
            if sum(cfg.get("machines", {}).get(m, {}).get("group") == group for m in used) > most:
                return f"only {most} machines of {group} at once"
