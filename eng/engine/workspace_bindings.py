"""Explicit callbacks for workspace operations."""
from dataclasses import dataclass
from typing import Callable


@dataclass
class WorkspaceBindings:
    folder: Callable
    faults: Callable
    warn_free_ok: Callable
    team: Callable
    data: Callable
    missed: Callable
    whose: Callable
    write: Callable
    in_use: Callable
    hm: Callable
    clock: Callable
    transaction: Callable
    note: Callable
    now: Callable
    localtime: Callable
    strftime: Callable
    warned_free_ok: set
    patience: Callable
    max_idle_ok: Callable
    machine_holds_state: Callable
    invalidate_models: Callable
    remember_server: Callable
    value: Callable
    clear_idle_ok: Callable
    idle_ok_state: Callable
    clear_machine_hold: Callable
    drop_busy_notices: Callable
