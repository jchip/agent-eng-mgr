from dataclasses import dataclass
from typing import Optional

SENIORITY = ("junior", "senior", "staff", "srstaff", "principal")


def rank_order(cfg, level, who):
    """Lower scores get first choice. Unranked members tie with juniors for preference only."""
    levels = cfg["levels"]
    rank = SENIORITY.index(cfg["members"][who].get("seniority", "junior"))
    if level == levels[-1] and len(levels) > 1:
        return -rank
    return rank if level == levels[0] else 0


@dataclass(frozen=True)
class Member:
    id: str
    group: str
    levels: tuple
    rest_minutes: Optional[int]
    seniority: Optional[str] = None

    @classmethod
    def from_config(cls, who, settings):
        return cls(who, settings["group"], tuple(settings["levels"]), settings.get("rest_minutes"),
                   settings.get("seniority"))

    def not_for(self, level, only, never, minimum=None):
        mine = {self.id, self.group}
        if mine.intersection(never) or (only and not mine.intersection(only)):
            return "it is for somebody else"
        if level not in self.levels and self.id not in only:
            return f"its level is {level}"
        if minimum and (not self.seniority or SENIORITY.index(self.seniority) < SENIORITY.index(minimum)):
            return f"needs seniority {minimum} or higher"

    def rest_until(self, ended, now):
        if ended is not None and self.rest_minutes:
            until = ended + self.rest_minutes * 60
            if until > now:
                return until
