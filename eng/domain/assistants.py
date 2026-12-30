"""Capabilities of trusted built-in assistants."""
from dataclasses import dataclass
from typing import Optional

from .errors import ValidationError


@dataclass(frozen=True)
class Profile:
    name: str
    label: str
    external: bool
    numbered: bool
    percent: bool = False
    cache_seconds: Optional[int] = None
    foreground: Optional[str] = None

    @property
    def token_adapter(self):
        return self.external and not self.percent


PROFILES = {
    "codex": Profile("codex", "Codex", external=True, numbered=False, percent=True, cache_seconds=1800),
    "claude": Profile("claude", "", external=False, numbered=True),
    "agy": Profile("agy", "agy", external=True, numbered=True, foreground="agy"),
}
LEGACY_PERCENT = "codex"  # Early lead snapshots stored only context_left.


def profile(name=None):
    if name is None:
        return PROFILES["claude"]
    if not isinstance(name, str) or name not in PROFILES:
        raise ValidationError(f"unknown assistant: {name}")
    return PROFILES[name]


def member(m):
    return profile(m.get("agent"))
