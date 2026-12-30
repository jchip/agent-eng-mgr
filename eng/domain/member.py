from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Member:
    id: str
    group: str
    levels: tuple
    rest_minutes: Optional[int]

    @classmethod
    def from_config(cls, who, settings):
        return cls(who, settings["group"], tuple(settings["levels"]), settings.get("rest_minutes"))

    def not_for(self, level, only, never):
        mine = {self.id, self.group}
        if mine.intersection(never) or (only and not mine.intersection(only)):
            return "it is for somebody else"
        if level not in self.levels and self.id not in only:
            return f"its level is {level}"

    def rest_until(self, ended, now):
        if ended is not None and self.rest_minutes:
            until = ended + self.rest_minutes * 60
            if until > now:
                return until
