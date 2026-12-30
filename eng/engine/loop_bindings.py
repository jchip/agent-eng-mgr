"""Explicit services provided to the loop by the composition root."""
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class LoopBindings:
    blocked: Callable
    checked: Callable
    command: Callable
    continues_work: Callable
    data: Callable
    drop_until: Callable
    folder: Callable
    hm: Callable
    member_free: Callable
    misfit: Callable
    no_machine: Callable
    pending_stop: Callable
    pick: Callable
    rest_until: Callable
    team: Callable
    write: Callable
    program: Callable
