"""Explicit CLI callbacks."""
from dataclasses import dataclass
from typing import Callable


@dataclass
class DispatchBindings:
    init: Callable
    team: Callable
    folder: Callable
    as_json: Callable
    show: Callable
    stats: Callable
    status: Callable
    screen: Callable
    config: Callable
    me: Callable
    next_task: Callable
    report: Callable
    answer: Callable
    take: Callable
    until: Callable
    free_hint: Callable
    free_task: Callable
    open_task: Callable
    data: Callable
    held: Callable
    free: Callable
    out: Callable
    idle_ok: Callable
    hold_machine: Callable
    later: Callable
    stop_msg: Callable
    end_wait_msg: Callable
    add_batch: Callable
    change: Callable
    whose: Callable
    parser: Callable
    do: Callable
    terminal_text: Callable
    plugin_run: Callable
    request_stop: Callable
    start_team: Callable
    supervisor_run: Callable
    run_failed: Callable
    beside: Callable
    watch: Callable
    loop_run: Callable
    last_rounds: Callable
    timed_run: Callable
    save: Callable
    compact: Callable
    checkpoint: Callable
    mode: Callable
    wait: Callable
    short: Callable
    told: Callable
    notice_session: Callable
    read_notices: Callable
    nothing_new: Callable
    mark_read: Callable
    placed: Callable
    team_back: Callable
    team_set: Callable
    team_add: Callable
    team_recover: Callable
    team_plan: Callable
    team_apply: Callable
    team_reshuffle: Callable
    team_integrate: Callable
    task_owner: Callable
    now: Callable
    whole: Callable
    program: Callable
    chat_run: Callable = None
    lead_reset: Callable = None
    remote: Callable = None
    remote_answer: Callable = None
    idle_confirm: Callable = None
