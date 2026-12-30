# Architecture of eng

## 1. Goals and Today's Problems

Today (branch `wake-lead-1161`), `eng` spans 7 files and 5,983 lines with 254 functions/methods and only 4 small classes (`No`, `Planned`, `Screen`, `LeadWake`).

| File | Lines | Functions / Methods | SQL Sites | Problems |
|---|---:|---:|---:|---|
| `eng/loop.py` | 2,983 | 106 | 112 | Zero classes. `of_member` is 191 lines, `one_round` is 144, `decide_notify` is 115. Mixes probing, rules, SQL, typing, and check-ins. |
| `eng/eng.py` | 1,964 | 91 | 106 | Mixes CLI parsing, config validation, domain rules, SQL, and formatting. Imports `loop`, `shuffle`, `dash`, and `lead_wake`. |
| `eng/dash.py` | 416 | 25 | 8 | Duplicates DB opening and runs as a second polling process beside `eng run`. |
| `eng/window.py` | 218 | 13 | 0 | Stateless helpers reading raw config dicts. |
| `eng/lead_wake.py` | 204 | 9 | 5 | Mixes SQL, tmux typing, and retry logic in one class; imports `eng`, `window`, and `loop`. |
| `eng/shuffle.py` | 157 | 9 | 11 | Reaches into `eng` and `loop` internals and runs raw SQL. |
| `eng/type_line.py` | 41 | 1 | 0 | Reaches into `eng`, `loop`, and `window`. |

Key structural faults today:
1. Circular imports connect `eng.py` <-> `loop.py`, `eng.py` <-> `shuffle.py`, `eng.py` <-> `dash.py`, and `eng.py` <-> `lead_wake.py` <-> `loop.py`.
2. Raw SQL lives in five files (`eng.py`, `loop.py`, `shuffle.py`, `dash.py`, `lead_wake.py`).
3. Forty-three unrelated runtime keys live as JSON blobs in a single key-value table named `loop`.
4. Domain rules operate on untyped dicts and raw SQLite rows, so logic cannot be tested without SQLite and monkeypatched clocks.
5. Separate loops run in separate places (`eng run`, `eng dash` child, `eng wait`, and agent-owned timers).

Target architecture:
- Rich object-oriented domain with real entities, value types, and enums. Zero SQL, tmux, files, or clock inside the domain.
- One SQLite repository layer (`store/`) owning all SQL, transactions, and numbered migrations. Zero `loop` key-value table.
- One `Agent` interface (`agents/`) with `ClaudeAgent`, `AgyAgent`, and `FakeAgent`, plus `Tmux` behind its own class.
- Pure `Rule` classes (`rules/`) taking a read-only `Snapshot` and returning typed `Action` objects. One `ActionExecutor` performs side effects.
- One process (`Engine`) with one timed `EventQueue` for rounds, timers, monitors, schedules, hosted jobs, and dashboard updates.
- One small `Supervisor` in the single tmux window `eng-mgr` that watches the engine's heartbeat, restarts it on failure or stall, and is respawned by CLI commands if it dies.
- Python 3.9+ standard library only.

---

## 2. Package Layout and Dependency Rules

`eng/eng.py` and `eng/type_line.py` stay as thin CLI entrypoints (~20 lines each) so existing aliases and `team.json` paths keep working. All code lives in seven packages under `eng/`.

```text
eng/
  eng.py                  Thin CLI entrypoint (calls cli.app.main)
  type_line.py            Thin answer_send entrypoint (calls agents.tmux + agents.agy)
  domain/                 Pure OOD model: entities, value types, enums, Timed, Team, TaskQueue
  store/                  SQLite Database, UnitOfWork, Migrator, and Repository classes (ALL SQL)
  agents/                 Agent ABC, ClaudeAgent, AgyAgent, FakeAgent, Tmux, ProcessRunner, ShellGate
  rules/                  Read-only Snapshot, Action types, and one small Rule class per decision
  engine/                 EventQueue, Engine, ActionExecutor, JobRunner, job_shim, Supervisor, LeadWaiter
  views/                  SnapshotBuilder, DashboardView, StatusTextView, StatusJsonView, StatsView, CheckinView
  cli/                    CliApp, CliContext, Command ABC, and one Command class per subcommand
```

Strict acyclic dependency direction (checked automatically by `tests/test_arch.py`):

```text
                       +-------+
                       |  cli  |
                       +---+---+
                           |
            +--------------+--------------+
            v              v              v
       +--------+      +-------+      +-------+
       | engine |----->| views |      | store |
       +---+----+      +---+---+      +---+---+
           |               |              |
     +-----+-----+         |              |
     v           v         v              |
+--------+   +-------+     |              |
| agents |   | rules |<----+              |
+---+----+   +---+---+                    |
    |            |                        |
    +------------+------------------------+
                 v
           +----------+
           |  domain  |   (stdlib pure types only: dataclasses, enum, abc, typing)
           +----------+
```

Nothing imports upward. `domain/` imports nothing from `store/`, `agents/`, `rules/`, `engine/`, `views/`, `cli/`, `sqlite3`, `subprocess`, `os`, `time`, `glob`, or `fcntl`.

---

## 3. Domain Layer (`eng/domain/`)

The domain owns both data and behaviour. Every state is an `Enum`. Times, durations, leases, quotas, and context sizes are small immutable value types. No raw dicts or loose strings cross domain boundaries.

### 3.1 Text Class Diagram

```text
+-----------------------------------------------------------------------------+
|                              domain/values.py                               |
|  Enums: TaskState, ReportKind, NoticeMark, ActionKind, LoopMode,            |
|         AgentState, JobState, WakeMode                                      |
|  Values: Timestamp, Duration, ClockTime, QuietWindow, ContextSize, Quota,   |
|          PaneId, MemberId, SessionPin, Lease, MachineHold, BusyStatus,      |
|          IdleOk, Handoff, Reservation, AgentSnapshot, FixedLine             |
+-----------------------------------------------------------------------------+

+------------------+       1     * +------------------+      1    1 +-----------------+
|       Team       |<>------------>|      Member      |------------>| AgentSnapshot   |
|------------------|               |------------------|             | (from Agent)    |
| config           |               | id, name, group  |             +-----------------+
| members          |               | levels, first    |
| machines         |               | takes_first      |      0..1   +-----------------+
| queue            |               | rest_minutes     |<>---------->| Handoff / IdleOk|
| reservations     |               | out_reason       |             +-----------------+
| jobs, monitors   |               | main/side task   |
| schedules        |               |------------------|
|------------------|               | can_take(task)   |
| assign_next()    |               | is_free(now)     |
| resolve_member() |               | needs_clear()    |
| plan_shuffle()   |               | mark_out/idle_ok |
+---+----------+---+               +------------------+
    | 1        | 1
    |          v
    |    +------------------+       1     * +------------------+      1    * +--------+
    |    |    TaskQueue     |<>------------>|       Task       |<>---------->| Report |
    |    |------------------|               |------------------|             +--------+
    |    | tasks            |               | id, state, kind  |
    |    |------------------|               | priority, level  |
    |    | pick_for()       |               | member_id, hold  |
    |    | blocked_reason() |               | due, not_before  |
    |    | has_cycle()      |               |------------------|
    |    | actionable_for() |               | start(member)    |
    |    +------------------+               | report(...)      |
    |                                       | hold(why)        |
    | 1                                     | answer(text)     |
    | *                                     | defer() / drop() |
    v                                       +------------------+
+------------------+
|     Machine      |       +------------------+
|------------------|       |      Notice      |
| name, group      |       |------------------|
| lease: Lease     |       | key, mark, text  |
| hold: MachineHold|       | action, told_at  |
| busy: BusyStatus |       | typed_at         |
|------------------|       |------------------|
| is_available()   |       | is_read()        |
| lease_to()       |       | is_typed()       |
| release()        |       | mark_told(at)    |
| hold_for_lead()  |       | mark_typed(at)   |
+------------------+       +------------------+

                       +-------------------------+
                       |     <<abstract>>        |
                       |         Timed           |
                       |-------------------------|
                       | id, owner_id, paused    |
                       | cancelled, next_run_at  |
                       |-------------------------|
                       | due(now) -> bool        |
                       | fire(now) -> FirePlan   |
                       | pause() / resume()      |
                       | cancel()                |
                       +------------+------------+
                                    ^
          +-------------------------+-------------------------+
          |                         |                         |
+---------+---------+     +---------+---------+     +---------+---------+
|        Job        |     |      Monitor      |     |     Schedule      |
|-------------------|     |-------------------|     |-------------------|
| payload: Payload  |     | until: Timestamp  |     | trigger: Trigger  |
| trigger: Trigger  |     +---------+---------+     | target_kind       |
| wake: WakePolicy  |               ^               | target_id         |
| cwd, timeout      |       +-------+-------+       | message           |
| machine_name      |       |               |       +-------------------+
| runs: list[JobRun]| +-----+-----+   +-----+---------+
+-------------------+ |LogMonitor |   |CommandMonitor |
  |       |       |   |file, pos  |   |argv, interval |
  v       v       v   |matches    |   |busy_map, tell |
Payload Trigger Wake  +-----------+   +---------------+
  ^       ^
  |       +-- RunNow, AtTime, AfterDelay, EveryInterval, DailyAt
  +-- Command, Script, ScriptFile
```

### 3.2 Errors (`domain/errors.py`)

| Class | Purpose |
|---|---|
| `DomainError` | Base class for all refused domain operations (replaces `eng.No`). Printed by CLI as `NOT DONE: <msg>`. |
| `InvalidTransition` | Raised by `Task`, `Job`, or `Notice` when a state transition is illegal. |
| `ValidationError` | Raised on bad config, bad timestamps, bad report text, or bad identifiers. |
| `NotAllowed` | Raised when a non-lead runs a lead-only action or a member reports another member's task. |
| `NotFound` | Raised when a task, machine, member, or job ID does not exist. |
| `Conflict` | Raised on machine lease conflict, dependency cycle, or duplicate lock. |

### 3.3 Enums and Value Types (`domain/values.py`)

All value types are `@dataclass(frozen=True)`. Validation runs in `__post_init__`. Nobody can mutate them.

| Type | Fields | Methods | Invariants |
|---|---|---|---|
| `TaskState` | Enum: `READY`, `RUNNING`, `WAITS`, `RED`, `DONE`, `DROPPED` | `is_open() -> bool` | Closed set of 6 states. |
| `ReportKind` | Enum: `GREEN`, `DONE`, `RED`, `RED_KEEP`, `QUESTION`, `WAIT`, `GO`, `NOGO`, `ANSWER` | `target_state() -> TaskState \| None` | Closed set of 9 report kinds. |
| `NoticeMark` | Enum: `ACT`, `NOW`, `LATER` | `sort_rank() -> int` | `NOW` < `ACT` < `LATER`. |
| `ActionKind` | Enum: `NEXT`, `SAVE`, `CLEAR`, `RENAME`, `COMPACT`, `STOP`, `LATER_CMD`, `END_WAIT`, `RESTART` | `is_typed_line() -> bool` | Only these actions can ever be delivered to a pane or `send`. |
| `LoopMode` | Enum: `LIVE`, `DRY`, `OFF` | | Closed set of 3 modes. |
| `AgentState` | Enum: `IDLE`, `BUSY`, `SHELL`, `WAITING`, `GONE`, `UNKNOWN`, `UNREADABLE` | `is_quiescent() -> bool` | `IDLE` and `SHELL` are quiescent. |
| `JobState` | Enum: `ACTIVE`, `PAUSED`, `WAITING_MACHINE`, `DONE`, `CANCELLED` | `is_terminal() -> bool` | `DONE` and `CANCELLED` are terminal. |
| `WakeMode` | Enum: `NEVER`, `ALWAYS`, `ON_FAIL`, `ON_MATCH` | | Closed set of 4 wake modes. |
| `Timestamp` | `seconds: float` | `plus(Duration)`, `minus(Timestamp) -> Duration`, `format_hm(today_ymd)` | Finite number >= 0. |
| `Duration` | `seconds: float` | `from_minutes(m)`, `parse(text)`, `format_mins()`, `format_short()` | Finite number >= 0. |
| `ClockTime` | `hour: int`, `minute: int` | `parse("HH:MM")`, `next_after(now_local_tuple) -> Timestamp` | `0 <= hour <= 23`, `0 <= minute <= 59`. |
| `QuietWindow` | `start: ClockTime`, `end: ClockTime` | `parse("HH:MM-HH:MM")`, `contains(local_minutes) -> bool`, `end_hm() -> str` | `start != end` when active; supports midnight wrap. |
| `ContextSize` | `tokens: int` | `k` property, comparisons | `tokens >= 0`. |
| `Quota` | `percent: float` | `is_empty() -> bool`, `is_low(limit=5.0) -> bool` | `0.0 <= percent <= 100.0`. |
| `PaneId` | `value: str` | | Matches `^%\d+$`. |
| `MemberId` | `value: str` | | Matches `^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$`. |
| `SessionPin` | `pid: int`, `proc_start: str \| None` | `matches(other)` | `pid > 0`. |
| `Lease` | `machine`, `team_dir`, `project`, `holder_kind` (`"task"`\|`"job"`), `holder_id: int`, `until: Timestamp \| None` | `is_mine(team_dir)`, `is_expired(now)` | `holder_id > 0`. |
| `MachineHold` | `machine`, `by`, `why`, `since: Timestamp`, `until: Timestamp`, `expired_pending: bool` | `is_expired(now)` | `1 <= len(why) <= 300`, `until > since`. |
| `BusyStatus` | `machine`, `why`, `checks: tuple[str, ...]`, `fresh_until: Timestamp` | `is_fresh(now)` | Non-empty `why`. |
| `IdleOk` | `member_id`, `since: Timestamp`, `until: Timestamp`, `why`, `expired_pending: bool` | `is_expired(now)` | `until - since <= 45 min`, `1 <= len(why) <= 300`. |
| `Handoff` | `member_id`, `file_path`, `saved_at: Timestamp`, `session_id`, `deferred_task_id` | `is_fresh(now, max_age)` | Non-empty `file_path`. |
| `Reservation` | `task_id`, `member_id`, `not_before: Timestamp`, `created_at: Timestamp`, `warned_late: bool` | `is_due(now)` | `task_id > 0`. |
| `AgentSnapshot` | `state`, `since`, `context`, `quota`, `cache_ends`, `asked_at`, `wrote_at`, `session_id`, `session_name`, `model`, `short_turns`, `all_short`, `timer_end`, `why` | `idle_for(now)`, `cache_left(now, group_ttl)` | `context.tokens >= 0`, `short_turns >= 0`. |
| `FixedLine` | `action: ActionKind`, `member_id: MemberId`, `text: str` | `FixedLine.build(action, member_id, member_name, cmd_builder)` | Only factory that creates text for tmux panes. Rejects bad characters and unallowed actions. |

### 3.4 Core Entity Classes

#### `Task` (`domain/task.py`)
- **Fields**: `id: int`, `title: str`, `kind: str`, `priority: int`, `level: str`, `state: TaskState`, `member_id: str | None`, `job_file: str`, `done_when: str`, `note: str`, `hold_reason: str`, `needs_look: bool`, `look_level: str`, `side: bool`, `minutes: int | None`, `not_before: Timestamp | None`, `due: Timestamp | None`, `changed_at: Timestamp`, `continues_task_id: int | None`, `quiet_window: QuietWindow | None`, `escalate: bool`, `after_ids: set[int]`, `looks_at_ids: set[int]`, `machine_names: set[str]`, `only_who: set[str]`, `never_who: set[str]`, `look_by_who: set[str]`, `worked_by: set[str]`, `reports: list[Report]`, `state_file: str | None`, `prefer_member_id: str | None`.
- **Methods**:
  - `start(member_id, now)` -> `READY -> RUNNING`. Sets `member_id`, `due`, adds to `worked_by`, clears `prefer_member_id`.
  - `report(kind, member_id, line, file_path, now, keep=False, escalate=False, wait_until=None) -> ReportOutcome` -> validates rules, records `Report`, executes state transition, returns outcome flags (release machines, record rest, spawn/reopen look, return work).
  - `hold(why, now)` -> open task -> `WAITS` with `hold_reason`, clears `due`.
  - `release_hold(now)` -> `WAITS` (held) -> `READY`, clears `hold_reason`.
  - `answer(lead, text, file_path, now) -> Report` -> `WAITS`/`RED` (unheld) -> `READY`, appends `ANSWER` report, clears `note`.
  - `defer(member_id, not_before, state_file, now)` -> `RUNNING` -> `READY`, clears `member_id`/`due`, sets `not_before`, `state_file`, `prefer_member_id`.
  - `hand_back(member_id, why, now)` -> `RUNNING` -> `READY`, clears `member_id`/`due`, adds `member_id` to `never_who`.
  - `reopen_for(member_id, note, now)` -> `DONE`/`RED` -> `READY` for returning work or second-look reruns.
  - `drop(open_waiters, held_machines, now)` -> open task -> `DROPPED`.
  - `edit(patch, now)` -> applies validated field edits and state changes via `new_state` rules.
  - `is_look()`, `is_open()`, `is_held()`, `waits_for(tasks_by_id)`, `is_nogo_urgent(report, tasks_by_id, patterns, now)`, `last_report()`, `answered_for(member_id)`.
- **Invariants**:
  1. `state == RUNNING` implies `member_id is not None`.
  2. `hold_reason != ""` implies `state == WAITS`.
  3. `priority in (1, 2, 3)`. `title.strip() != ""`.
  4. A look task never accepts `DONE` or `RED --keep`; a non-look task never accepts `GO` or `NOGO`.
  5. `DONE`, `RED`, `GO`, and `NOGO` reports always carry a non-empty `file_path`.
  6. `continues_task_id != id`. Dependency graph is acyclic.
  7. `DONE` and `DROPPED` tasks ignore late reports on state (report is stored, state stays terminal).
- **Mutation authority**: Only `Task` methods mutate `Task.state` and `Task` fields. Commands and `Team` call `Task` methods; rules never mutate `Task`.

#### `Member` (`domain/member.py`)
- **Fields**: `id: MemberId`, `name: str`, `group: str`, `levels: tuple[str, ...]`, `pane_fallback: PaneId | None`, `window_index: int | None`, `is_first: bool`, `takes_first: tuple[str, ...]`, `rest_minutes: int | None`, `out_reason: str | None`, `context_limit: ContextSize | None`, `waits_ok: bool`, `agent_kind: str`, `has_send: bool`, `has_answer_send: bool`, `has_restart: bool`, `main_task_id: int | None`, `side_task_id: int | None`, `waiting_task_ids: tuple[int, ...]`, `held_task_ids: tuple[int, ...]`, `rest_from: Timestamp | None`, `idle_ok: IdleOk | None`, `handoff: Handoff | None`, `agent_snapshot: AgentSnapshot | None`, `last_task_id: int | None`, `busy_after_idle_at: Timestamp | None`, `end_wait_busy_at: Timestamp | None`, `out_clear_done: bool`, `out_keep_context: bool`, `wait_history: tuple[int, ...]`, `old_names: tuple[str, ...]`.
- **Methods**:
  - `is_out()`, `is_resting(now) -> Timestamp | None`, `is_idle_ok(now) -> bool`
  - `is_free(now, reservations, team) -> bool`
  - `is_busy_with_work(active_until_tasks, held_machine_tasks) -> bool`
  - `can_take(task, team, now) -> tuple[bool, str | None]`
  - `not_for(task) -> str | None`, `misfit(task, queue) -> str | None`, `rest_reason(task, reservations, now) -> str | None`
  - `continues(task, prev_task) -> bool`
  - `can_type_context() -> bool`, `uses_send(action) -> bool`, `external_clear_blocked() -> bool`
  - `over_context_limit(next_task, prev_task, never_reason) -> str | None`
  - `mark_out(why, keep_context, now)`, `clear_out()`, `mark_idle_ok(until, why, now)`, `clear_idle_ok()`, `record_rest(now)`, `record_handoff(handoff)`, `consume_handoff()`
  - `plain_status(team, now) -> str`
- **Invariants**:
  1. `takes_first` is a subset of `levels`.
  2. `rest_minutes is None or rest_minutes >= 1`.
  3. `has_answer_send` implies `has_send`.
  4. At most one running non-side task and one running side task.
  5. `idle_ok` duration never exceeds 45 minutes.
- **Mutation authority**: `Team` and member-scoped CLI commands (`out`, `idle-ok`, `save`, `next`, `report`) mutate `Member` inside a `UnitOfWork`. Rules read only an immutable view.

#### `Machine` (`domain/machine.py`)
- **Fields**: `name: str`, `group: str | None`, `lease: Lease | None`, `hold: MachineHold | None`, `busy: BusyStatus | None`.
- **Methods**:
  - `is_available(now, for_holder=None) -> tuple[bool, str | None]`
  - `lease_to(team_dir, project, holder_kind, holder_id, until, now) -> Lease`
  - `release(by, team_dir, is_lead, owner_id, force=False) -> str | None`
  - `hold_for_lead(by, why, until, now)`
  - `release_hold()`
  - `is_overdue(now, holder_is_running) -> bool`
- **Invariants**:
  1. A machine cannot hold both a `Lease` and a `MachineHold` at the same time.
  2. Only the lease holder or a lead (or `--force` for another team's missing folder) may release a lease.
  3. A `BusyStatus` expires after `CHECK_TTL` (5 minutes).
- **Mutation authority**: `Team` (during task start/report/edit and job start/end) and `TakeCmd` / `FreeCmd` / `HoldMachineCmd` via `MachineRepo`.

#### `Notice` (`domain/notice.py`)
- **Fields**: `id: int | None`, `key: str`, `at: Timestamp`, `mark: NoticeMark`, `member_id: str | None`, `task_id: int | None`, `text: str`, `helper: str`, `action: ActionKind | None`, `told_at: Timestamp | None`, `typed_at: Timestamp | None`.
- **Methods**: `is_read() -> bool`, `is_typed() -> bool`, `is_lead_notice() -> bool`, `mark_told(at)`, `mark_typed(at)`.
- **Invariants**:
  1. `key` is unique across the database.
  2. `mark == ACT` iff `action is not None`.
  3. Once `typed_at` is set, `mark_typed()` raises `InvalidTransition` (never typed twice).
  4. `mark_typed()` also marks `told_at` so live actions do not wake the lead.
- **Mutation authority**: `ActionExecutor` inserts notices and calls `mark_typed()`. `LeadWaiter` calls `mark_told()`. `ModeCmd` marks pending dry `ACT` notices told on mode switch.

#### `TaskQueue` (`domain/queue.py`)
- **Fields**: `tasks: dict[int, Task]`.
- **Methods**: `get(task_id)`, `open_tasks()`, `ready_tasks()`, `pick_for(member, team, now, side_only=False)`, `blocked_reason(task, team, now)`, `blocked_except_time(task, team, now)`, `has_cycle(task_id, deps)`, `assignable_ready_count(team, now)`, `actionable_for(members, team, now)`, `deferred_summary(now)`, `unblock_hint(team, free_members)`, `coming_free_soon(member, team, now, horizon)`.
- **Invariants**:
  1. Dependency graph (`after_ids | looks_at_ids`) has no cycles.
  2. Selection order is deterministic: `(returning_to_me, not_my_takes_first, not_any_takes_first, not_preferred, priority, leave_for_first, -level_index, id)`.
- **Mutation authority**: `Team` adds/edits tasks in `TaskQueue`; all state transitions go through `Task` methods.

#### `Team` (`domain/team.py`)
- **Fields**: `config: TeamConfig`, `members: dict[str, Member]`, `machines: dict[str, Machine]`, `queue: TaskQueue`, `reservations: dict[int, Reservation]`, `jobs: dict[int, Job]`, `monitors: dict[int, Monitor]`, `schedules: dict[int, Schedule]`.
- **Methods**: `resolve_member(given, pane_owner=None)`, `require_lead(who, action)`, `called(who)`, `machine_group_limit_hit(wants)`, `preferred_free_reason(task, member, now)`, `assign_next(member_id, now, only_task_id=None)`, `plan_shuffle(new_cfg, hands, now)`, `apply_shuffle(plan, now)`, `compute_stats(events, notices, lo, now)`.
- **Invariants**:
  1. Every member's group, levels, and `takes_first` exist in `config`.
  2. Every running task's `member_id` exists in `members`.
  3. Active machine leases in any machine group never exceed `config.limits.machine_groups[g]`.
  4. Active running tasks of priority `p` never exceed `config.limits.running_at_most[p]`.
  5. Member IDs never collide with member display names, groups, or lead names.
- **Mutation authority**: CLI commands and `ActionExecutor` load `Team` via repositories inside a `UnitOfWork`, invoke domain methods, and persist changes.

#### `Timed`, `Job`, `Monitor`, `Schedule` (`domain/timed.py`)
- **`Timed` (ABC)**:
  - Fields: `id: int`, `owner_id: str`, `paused: bool`, `cancelled: bool`, `next_run_at: Timestamp | None`, `last_run_at: Timestamp | None`.
  - Methods: `due(now) -> bool`, `fire(now) -> TimedFirePlan`, `pause()`, `resume(now)`, `cancel()`, `effective_owner(active_members, default_lead) -> str`.
  - Invariants: A `cancelled` item never returns `due(now) == True`. A `paused` item never fires until resumed. If `owner_id` is no longer an active member, `effective_owner()` returns the lead.
- **`Payload` (ABC)** -> `Command(argv)`, `Script(body, interpreter)`, `ScriptFile(path, args, initial_sha256, initial_mtime)`:
  - Invariants: `Command.argv` is non-empty. `Script.body` is non-empty. `ScriptFile.path` is absolute and non-empty.
- **`Trigger` (ABC)** -> `RunNow`, `AtTime`, `AfterDelay`, `EveryInterval`, `DailyAt`:
  - Methods: `next_after(now, last_run, run_count) -> Timestamp | None`, `is_repeating() -> bool`.
  - Invariants: `EveryInterval.interval >= 1 min` (or `>= 10s` for checks). `max_runs` if set is `>= 1`. After downtime, `AtTime` fires once with `late=True`; repeating triggers fire once and jump `next_run_at` strictly past `now` (never a backlog storm).
- **`WakePolicy`**: `mode: WakeMode`, `pattern: str | None`.
  - Methods: `should_wake(exit_code, timed_out, missing_file, matched) -> bool`.
  - Invariants: `mode == ON_MATCH` requires non-empty `pattern`.
- **`Job(Timed)`**:
  - Fields: `name`, `payload`, `trigger`, `wake`, `cwd`, `timeout: Duration`, `machine_name: str | None`, `state: JobState`, `run_count: int`, `active_run_id: int | None`, `runs: list[JobRun]`.
  - Methods: `due(now)`, `fire(now)` (returns `SkipAlreadyRunning`, `WaitForMachine`, or `LaunchJob`), `on_run_finished(run, now) -> WakeDecision`.
  - Invariants: Never two concurrent `JobRun`s for one `Job`. If `active_run_id is not None` when `due(now)` triggers, `fire()` emits a skipped `JobRun` and advances `next_run_at`. If `machine_name` is set, the job waits for a `Machine` lease before launching.
  - Mutation authority: `JobCmd` (create/pause/resume/cancel) and `Engine` / `ActionExecutor` (launch, skip, finish, reconcile).
- **`Monitor(Timed)`**:
  - `LogMonitor(Monitor)`: fields `file_path`, `matches`, `byte_pos`, `until`, `task_id`, `one_shot`, `ended_reason`, `matched_text`, `matched_line`. Methods: `apply_scan(new_pos, matched_text, matched_line, now)`. Replaces `eng until` and adds repeatable log monitors.
  - `CommandMonitor(Monitor)`: fields `name`, `argv`, `interval`, `timeout`, `until`, `is_project_check`, `wake`, `last_ok_at`, `busy_map`, `busy_seen`, `tell_lines`, `err_seq`, `seq`. Methods: `apply_result(parsed, now)`. Unifies `team.json` project `checks` and ad-hoc agent interval checks.
  - Mutation authority: `UntilCmd`, `MonitorCmd`, `ConfigCmd` (syncing project checks), and `ActionExecutor`.
- **`Schedule(Timed)`**:
  - Fields: `trigger: Trigger`, `target_kind` (`"job" | "wake_member" | "wake_lead" | "deferred_task"`), `target_id: str | int`, `message: str`.
  - Methods: `due(now)`, `fire(now)` -> returns action to start target job, wake member/lead, or reopen deferred task.
  - Mutation authority: `ScheduleCmd`, `LaterCmd`, and `ActionExecutor`.

#### `ConfigValidator` (`domain/config.py`)
- **Fields**: `TeamConfig`, `Limits`, `KindSpec`, `CheckSpec` (frozen dataclasses).
- **Methods**: `ConfigValidator.validate(raw: dict) -> list[str]` (exact place-prefixed errors), `ConfigValidator.validate_open_work(old_team, new_cfg) -> list[str]`.
- **Invariants**: Rejects unknown keys, invalid types, missing `kinds.look`, member/group/lead name collisions, `takes_first` outside `levels`, `answer_send` without `send`, `prepare_minutes` outside `2..5`, or dropping anything used by open work or held machines.

---

## 4. Store Layer (`eng/store/`)

`eng/store/` is the ONLY package that imports `sqlite3` or holds SQL statements.

### 4.1 Database, Transactions, and Read-Only Snapshots (`store/db.py`)
- `TeamFolder`: resolves `--dir`, then `$ENG_DIR`, then main git checkout `.temp/eng-mgr` (via a tiny git helper in `store/db.py`). Holds paths for `team.json`, `team.before.json`, `eng.db`, `machines.db`, `loop.lock`, `supervisor.lock`, `loop.log`, `rounds.log`, and `jobs/`.
- `Database`: opens `eng.db`, `ATTACH`es `machines.db` (or `machines_db`) as `use`, enables `PRAGMA foreign_keys = ON`, runs `Migrator.upgrade()`, and returns a `UnitOfWork` context manager.
- `UnitOfWork`: begins `BEGIN IMMEDIATE` on entry (locking both `eng.db` and shared `machines.db`), exposes repository instances (`uow.tasks`, `uow.team`, `uow.machines`, `uow.notices`, `uow.timed`, `uow.engine`, `uow.audit`), commits on clean exit, rolls back on exception. Supports explicit `uow.commit()` for the commit-before-Enter safety rule in `ActionExecutor`.
- `ReadOnlySnapshotDb`: opens `eng.db` and `machines.db` with `?mode=ro`, copies both into `:memory:` via `sqlite3.Connection.backup()`, and never writes a single byte to disk or blocks a running round. Replaces `dash.copied()`.

### 4.2 Numbered Migrations (`store/migrations.py`)
`Migrator` reads `PRAGMA main.user_version` and runs each migration in order inside `BEGIN IMMEDIATE`:
- **v1 -> v6**: kept verbatim from today so old databases upgrade without loss.
- **v7**: creates all new typed tables (`engine_state`, `lead_waiter`, `member_runtime`, `member_idle_ok`, `member_handoff`, `task_deferral`, `task_reservation`, `machine_hold`, `p1_machine_wait`, `task_bottleneck`, `checkin_batch`, `checkin_state`, `checkin_waited`, `notice_seen`, `jam_log_dedup`, `monitor`, `monitor_busy_state`, `monitor_tell_dedup`), adds columns `task.quiet_window`, `task.escalate`, `report.escalate`, and migrates all 43 existing JSON keys from `loop` into those tables.
- **v8**: `DROP TABLE loop` once all code reads/writes typed tables.
- **v9**: adds `schedule` table (and migrates any remaining timer metadata).
- **v10**: adds `job` and `job_run` tables for hosted background jobs, plus `use.machine_use.holder_kind` (`DEFAULT 'task'`) so jobs can lease machines alongside tasks.

### 4.3 Repository Classes

| Repository | Owned Tables / Files | Key Methods |
|---|---|---|
| `TaskRepo` | `task`, `task_after`, `task_looks_at`, `task_machine`, `task_who`, `worked_on`, `report`, `task_deferral` | `get(id)`, `load_queue()`, `save(task)`, `insert(task)`, `add_report(report)`, `delete_deferral(id)`, `done_since(ts)` |
| `TeamRepo` | `team.json`, `team.before.json`, `member_runtime`, `member_idle_ok`, `member_handoff`, `old_name`, `message` | `load_config()`, `write_config(cfg, backup=False)`, `load_members(cfg)`, `save_member(member)`, `pop_messages(member_id)`, `add_message(member_id, text)`, `record_old_name(name, member_id)` |
| `MachineRepo` | `use.machine_use`, `machine_hold`, `p1_machine_wait` | `load_machines(cfg, busy_map)`, `save_lease(lease)`, `delete_lease(machine)`, `release_for_holder(kind, id)`, `save_hold(hold)`, `delete_hold(machine)`, `sync_p1_waits(active)` |
| `NoticeRepo` | `notice`, `checkin_batch`, `checkin_state`, `checkin_waited`, `notice_seen`, `lead_waiter`, `task_bottleneck`, `jam_log_dedup` | `insert_if_new(notice)`, `mark_typed(id, at)`, `mark_told(ids, at)`, `unread_for_lead(mode)`, `recent_typed(limit)`, `last_typed_at(...)`, `load_batch()`, `save_batch()`, `update_waiter(...)`, `is_waiter_alive(now, pid_alive)` |
| `TimedRepo` | `job`, `job_run`, `monitor`, `monitor_busy_state`, `monitor_tell_dedup`, `schedule`, `task_reservation` | `load_jobs()`, `save_job(job)`, `save_run(run)`, `running_runs()`, `load_monitors()`, `save_monitor(mon)`, `load_schedules()`, `save_schedule(sched)`, `load_reservations()`, `save_reservations(res)` |
| `EngineStateRepo` | `engine_state` (single-row `id = 1`) | `load() -> EngineState`, `save(state)`, `touch_beat(now)`, `set_mode(mode)`, `record_restart(reason, at)` |
| `AuditLogRepo` | `log` table + `EventLog` (`loop.log`, `rounds.log`) | `append(who, task_id, act, at)`, `for_task(id)`, `all_since(ts)`, `last_task_for(member_id)`, `write_loop_log(at, text)`, `write_round_line(line)`, `read_last_rounds(minutes)` |

### 4.4 Mapping of Every Loose `loop` Table Key (43 of 43)

Every single key stored in the old `loop(name, value)` table moves to a typed table and column.

| Old `loop` Key | New Table and Column(s) | Owner Repo |
|---|---|---|
| `awake` | `engine_state.awake_at` | `EngineStateRepo` |
| `beat` | `engine_state.beat_at` | `EngineStateRepo` |
| `folder` | `engine_state.folder` | `EngineStateRepo` |
| `mode` | `engine_state.mode` | `EngineStateRepo` |
| `tmux` | `engine_state.tmux_pid`, `engine_state.tmux_start` | `EngineStateRepo` |
| `shuffled` | `engine_state.shuffled_at` | `EngineStateRepo` |
| `lead_woke` / `lead_wake` | `engine_state.lead_wake_tries`, `lead_wake_last_at`, `lead_wake_gone`, `lead_wake_pane` | `EngineStateRepo` |
| `warned_free_ok` | `engine_state.warned_free_ok` | `EngineStateRepo` |
| `waiter` | `lead_waiter.waiter_id` | `NoticeRepo` |
| `waiter_live` | `lead_waiter` (`waiter_id`, `pid`, `heartbeat_at`, `poll_every`) | `NoticeRepo` |
| `states` | `member_runtime` (`state`, `since_at`, `used_tokens`, `quota`, `cache_ends_at`, `asked_at`, `wrote_at`, `session_id`, `session_name`, `model`, `short_turns`, `all_short`, `timer_end_at`, `why`) | `TeamRepo` |
| `busy_after_idle` | `member_runtime.busy_after_idle_at` | `TeamRepo` |
| `end_wait_busy` | `member_runtime.end_wait_busy_at` | `TeamRepo` |
| `had_env` | `member_runtime.had_env` | `TeamRepo` |
| `pins` | `member_runtime.pin_pid`, `member_runtime.pin_proc_start` | `TeamRepo` |
| `heard` | `member_runtime.heard_name`, `member_runtime.heard_lead` | `TeamRepo` |
| `rest_from` | `member_runtime.rest_from_at` | `TeamRepo` |
| `out_clear` | `member_runtime.out_clear_at`, `member_runtime.out_clear_done` | `TeamRepo` |
| `out_keep` | `member_runtime.out_keep_context` | `TeamRepo` |
| `wait_hist` | `member_runtime.wait_hist_bits` | `TeamRepo` |
| `free_told` | `member_runtime.free_told_at` | `TeamRepo` |
| `idle_ok` | `member_idle_ok` (`member_id`, `since_at`, `until_at`, `why`, `expired_pending`) | `TeamRepo` |
| `idle_ok_expired` | `member_idle_ok.expired_pending` | `TeamRepo` |
| `saved` | `member_handoff` (`member_id`, `saved_at`, `file_path`, `session_id`, `deferred_task_id`) | `TeamRepo` |
| `deferred` | `task_deferral` (`task_id`, `file_path`, `prefer_member_id`, `deferred_at`) | `TaskRepo` |
| `task_quiet` | `task.quiet_window` | `TaskRepo` |
| `escalate_tasks` | `task.escalate` | `TaskRepo` |
| `escalated_reports` | `report.escalate` | `TaskRepo` |
| `reservations` | `task_reservation` (`task_id`, `member_id`, `not_before`, `created_at`, `warned_late`) | `TimedRepo` |
| `machine_holds` | `machine_hold` (`machine`, `by_who`, `why`, `since_at`, `until_at`, `expired_pending`) | `MachineRepo` |
| `machine_holds_expired` | `machine_hold.expired_pending` | `MachineRepo` |
| `p1_busy_since` | `p1_machine_wait` (`task_id`, `machine`, `first_seen_at`) | `MachineRepo` |
| `bottle` | `task_bottleneck` (`task_id`, `first_seen_at`) | `NoticeRepo` |
| `batch` | `checkin_batch` (`key`, `at`, `mark`, `member_id`, `task_id`, `text`, `helper`) | `NoticeRepo` |
| `seen` | `notice_seen` (`key`, `seen_at`) | `NoticeRepo` |
| `checkin_seq` | `checkin_state.seq` | `NoticeRepo` |
| `checkin_skip` | `checkin_state.last_skip_reason` | `NoticeRepo` |
| `checkin_last` | `checkin_state` (`last_at`, `last_free_json`, `last_ready_json`, `last_done_json`) | `NoticeRepo` |
| `checkin_waited` | `checkin_waited` (`wait_key`, `waited_at`) | `NoticeRepo` |
| `jam_log_queue` | `jam_log_dedup` (`kind='queue'`, `target`, `dedup_key`) | `NoticeRepo` |
| `jam_log_waits` | `jam_log_dedup` (`kind='waits'`, `target`, `dedup_key`) | `NoticeRepo` |
| `checks` | `monitor` (`kind='command'`) + `monitor_busy_state` + `monitor_tell_dedup` | `TimedRepo` |
| `untils` | `monitor` (`kind='log'`, `task_id`, `file_path`, `matches_json`, `byte_pos`, `until_at`, `ended_reason`, `matched_text`, `matched_line`) | `TimedRepo` |

---

## 5. Agents and System Boundary (`eng/agents/`)

All tmux, process-table, Claude session file, and external-command I/O lives in `eng/agents/`.

### 5.1 Classes in `eng/agents/`

| Class | Fields | Methods | Invariants / Responsibility |
|---|---|---|---|
| `Tmux` | `server_spec: str` (socket path or `-L` name) | `run(*args)`, `server_id() -> tuple[str, str] \| None`, `list_panes()`, `capture_pane(pane, ansi=False)`, `cursor_and_mode(pane)`, `send_literal(pane, text)`, `send_enter(pane)`, `rename_window(win_id, title)`, `plan_moves(placed)`, `apply_moves(todo)`, `ensure_window(name, cmd)` | Strips `$TMUX` from env so it never talks to the wrong server. Only class that invokes `tmux`. |
| `ProcessTable` | (stateless OS adapter) | `seats(panes) -> Callable[[int], tuple[str\|None, int]]`, `carriers(seat_fn) -> dict[str, set[str]]`, `pid_alive(pid) -> bool`, `proc_start(pid) -> str \| None`, `find_lockf_queues(patterns, min_age)` | Reads `ps` output safely with bounded timeouts. |
| `InputLineGuard` | `rule: str`, `prompt: str` | `strip_dim(row)`, `read_input_line(tmux, pane)`, `type_safely(tmux, pane, fixed_line, before_enter)`, `parse_timer_line(text, now)`, `screen_timer(tmux, pane, now)` | Rejects dialogs, copy mode, non-dim drafts, and mismatched echoes. Invokes `before_enter()` right before Enter so DB commits happen first. |
| `PaneLocator` | `tmux: Tmux`, `procs: ProcessTable` | `scan_signs(cfg) -> Signs`, `locate(cfg, signs, had_env, pins) -> PaneMap` | Finds Claude panes by session name or `SessionPin`, external panes by `ENG_MEMBER`, fallback pane number only when uncontested. |
| `ProcessRunner` | `default_timeout: int` | `run_bounded(argv, stdin_text, timeout, cwd=None) -> ProcessResult` | Never uses `shell=True`. Uses `start_new_session=True` and kills the process group (`SIGTERM` then `SIGKILL`) on timeout. |
| `ShellGate` | `gate_argv: tuple[str, ...] \| None` | `wrap(argv, cwd) -> list[str]` | Runs hosted job commands through the configured user shell gate (`meta.shell_gate`) as the same OS user. A job is never a way around a refused command. |
| `TranscriptReader` | `sessions_dir: str`, `projects_dir: str` | `list_sessions(seat_fn)`, `top_sessions(seat_fn)`, `read_last_step(jsonl_path, now)` | Reads tail 4 MiB of JSONL, skips `isSidechain`/`isMeta`/`<synthetic>`, handles `compact_boundary`, `queued_command`, and multi-tool turn durations. |
| `Agent` (ABC) | `member: Member`, `pane: PaneId \| None` | `probe(now) -> AgentSnapshot`, `deliver(fixed_line, before_commit) -> DeliveryResult`, `restart(before_commit) -> DeliveryResult` | Uniform interface for every member tool. Never accepts raw strings, only `FixedLine`. |
| `ClaudeAgent(Agent)` | `tmux`, `guard`, `transcripts`, `procs` | Implements `probe`, `deliver` (with mid-round re-check + `InputLineGuard.type_safely`), `restart` (unsupported -> error) | Reads Claude session JSON + JSONL. Refuses panes owned by another member's session. |
| `AgyAgent(Agent)` | `state_cmd`, `send_cmd`, `answer_send_cmd`, `restart_cmd`, `tmux`, `guard`, `runner` | Implements `probe` (runs `state_cmd` + checks `screen_timer`), `deliver` (passes `FixedLine.text` on stdin to `send` or `answer_send`), `restart` (runs `restart_cmd`) | Covers agy and any external agent tool with CLI hooks. Runs `send` outside DB lock. |
| `FakeAgent(Agent)` | `snapshot: AgentSnapshot`, `delivered: list[FixedLine]`, `fail_reason: str \| None` | Implements `probe`, `deliver`, `restart`, plus test helpers `set_state(...)` | Pure in-memory test double. No files, no tmux, no subprocesses. |
| `AgentFactory` | `tmux`, `procs`, `guard`, `transcripts`, `runner` | `build(member, pane, cfg_entry) -> Agent` | Returns `AgyAgent` if `state` or `send` is configured, else `ClaudeAgent`. |

---

## 6. Rules Layer (`eng/rules/`)

Every decision in the loop is a small class implementing `Rule`:

```python
class Rule(ABC):
    @abstractmethod
    def evaluate(self, snap: Snapshot) -> list[Action]:
        ...
```

Rules are 100% pure. They take a frozen `Snapshot` and return typed `Action` objects. No rule imports `sqlite3`, `subprocess`, `Tmux`, `Agent`, `time`, or opens files. Even file metadata needed for direct-clear or handoff checks (`exists`, `size`, `mtime`) is gathered once before rules run and placed in `snap.file_stats`.

### 6.1 Read-Only Snapshot and Typed Actions

- **`Snapshot`** (`rules/snapshot.py`, `@dataclass(frozen=True)`):
  - `now: Timestamp`, `team: Team`, `engine_state: EngineState`, `agent_snapshots: dict[str, AgentSnapshot]`, `file_stats: dict[str, FileStat]`, `notices_by_key: dict[str, Notice]`, `recent_reports: tuple[Report, ...]`, `batch: tuple[BatchItem, ...]`, `seen_keys: frozenset[str]`, `checkin_state: CheckinState`, `active_queues: tuple[LockQueue, ...]`, `check_results: tuple[CheckRunResult, ...]`, `load_avg: float`, `cpu_count: int`, `restarted_numbered_members: frozenset[str]`, `lead_waiter_alive: bool`, `lead_pane_states: dict[str, AgentSnapshot]`, `last_lead_edit_at: Timestamp | None`, `done_today: tuple[Task, ...]`, `recent_typed: tuple[Notice, ...]`, `supervisor_restarts: tuple[RestartEvent, ...]`.
- **`Action`** (`rules/actions.py`, frozen dataclasses):
  - `EmitNotice(notice: Notice)`
  - `DeliverAction(member_id, action: ActionKind, key, task_id, text, allow_shell, direct_clear_file=None)`
  - `WakeLeadAction(lead_name, pane, text, count)`
  - `EmitCheckin(notice: Notice, free_told_ids, expired_idle_ok_ids, snapshot_data, reason, count, oldest_age)`
  - `SkipCheckin(reason, wait_key=None)`
  - `UpdateReservations(reservations: dict[int, Reservation])`
  - `UpdateP1Busy(active: dict[tuple[int, str], Timestamp])`
  - `UpdateBottlenecks(active: dict[int, Timestamp])`
  - `UpdateWaitHistory(history: dict[str, tuple[int, ...]])`
  - `MarkOutClearDone(member_id)`
  - `ClearExpiredMachineHolds()`
  - `DropBusyBatch(pairs: frozenset[tuple[str, str]])`
  - `LogDiagnostic(dedup_kind, target, dedup_key, message)`
  - `FireTimed(timed_id: int, timed_kind: str, late: bool)`

### 6.2 Rule Classes

Each rule owns one clear slice of the old `loop.py` and stays under 50 lines per method.

| Rule Class | Module | Decision Owned |
|---|---|---|
| `ReportRule` | `rules/reports.py` | Turns unseen reports into `NOW` or `LATER` notices. Deduplicates identical reports within 5 min. Classifies `WAIT` and escalates urgent `NOGO`. |
| `OvertimeRule` | `rules/time_rules.py` | Notices for tasks past `due` and machines held past `until` (or held by non-running tasks). Marks `NOW` if another task waits for the machine. |
| `MachineHoldRule` | `rules/machines.py` | Emits one `LATER` notice when a lead machine hold expires, then clears the pending flag. |
| `P1BusyMachineRule` | `rules/machines.py` | Tracks P1 READY tasks stuck on check-busy machines and escalates to `NOW` after 10 min. |
| `TimedMachineBlockRule` | `rules/machines.py` | Warns `NOW` starting 5 min before a timed READY task's `not_before` if a machine blocks it, naming the machine and holder. |
| `BottleneckRule` | `rules/queue_rules.py` | Notices when a P1/P2 READY task has only busy eligible members for >= 15 min, with concrete unblock hints. |
| `TimedReservationRule` | `rules/timed_prep.py` | Reserves a fitting member 2 to 5 min before a timed READY task, sends `STOP` to a busy lower-priority member once, warns `NOW` at <= 1 min. |
| `MemberHealthRule` | `rules/member_health.py` | Alerts `NOW` on `waiting`/`gone`/`unreadable` >= 2 min, busy stuck >= 25 min (excluding sleep gaps), and `LATER` on quota < 5%. |
| `MemberTimerRule` | `rules/member_health.py` | Prompts `LATER_CMD` when a member sleeps on its own screen timer > 5 min away on a running task. |
| `MemberContextRule` | `rules/member_ctx.py` | Manages `/compact` near cache end, save-first vs direct `/clear`, `--continues` / waiting-for-look context retention, per-group `idle_context` and `cache_minutes`, bad handoff notices, and external clear guards (`RESTART` / `END_WAIT` / `NOW`). |
| `OutMemberClearRule` | `rules/member_ctx.py` | Clears context once for a member marked `out` unless `--keep-context` was set. |
| `MemberRenameRule` | `rules/member_work.py` | Emits `RENAME` after `eng team apply` until the session's own name matches. |
| `MemberUntilRule` | `rules/member_work.py` | Emits timeout `NOW` notice and `NEXT` wake-up when a `LogMonitor` (`eng until`) ends. |
| `MemberWorkRule` | `rules/member_work.py` | Handles 2-min idle reminder (with bounded repeat on continued idleness), 5-min idle `NOW` alert, post-clear recovery for running main and side tasks, `answer_send` wake-up, leftover-shell handling, and idle next-task handout. |
| `JamRule` | `rules/jams.py` | Detects `lockf` queues under low CPU load, mostly-waiting members (16/20 rounds) + side-task offer, and short-turn spinning with >= 100k context. |
| `CheckNoticeRule` | `rules/checks.py` | Applies parsed `CommandMonitor` (`checks`) results: busy-machine dedup (10-min free reset, max 3 unheld tasks named), 20-min unchanged `tell` repeat, and `check-err` `NOW` notices. |
| `CheckinRule` | `rules/checkin.py` | Batches `LATER` notices, evaluates 30-min summary / half-team-free / decision-free / P1-wait triggers, applies `LEAD_QUIET` and `SOON` wait-once, and formats the <= 15-line consolidated notice via `CheckinView`. |
| `LeadWakeRule` | `rules/lead_wake.py` | Emits `WakeLeadAction` (`Run: eng notices`) when unread notices exist, no live `eng wait` runs, mode is `live`, and retry schedule is due (immediate try 1, 5 min after try 1, 10 min after try 2+). Tracks pane-gone and 3-try dashboard alarm state. |
| `TmuxRestartRule` | `rules/member_health.py` | Emits `NOW` notice when tmux server PID/start changed for members relying on fallback pane numbers. |
| `TimedDispatchRule` | `rules/timed_dispatch.py` | Inspects all `Job`, `Monitor`, and `Schedule` items in `snap.team` and emits `FireTimed` for every item where `item.due(now)` is true. |

`RuleSet` runs all rules in deterministic order and hands the resulting `list[Action]` to `ActionExecutor`.

---

## 7. Engine, Self-Healing, and Hosted Jobs (`eng/engine/`)

One process runs everything for one team, inside the single tmux window `eng-mgr`. No second loop, no separate dashboard subprocess, and no agent-side watcher exists.

### 7.1 Single Timed Event Queue (`engine/queue.py`, `engine/engine.py`)

`EventQueue` wraps Python's `heapq` around `ScheduledEvent(due_at: float, seq: int, kind: EventKind, ref_id: int | None)`.

`Engine` holds `loop.lock` (`fcntl.flock` + `os.path.samestat` verification) and runs ONE main loop:

```text
Supervisor (foreground in tmux window "eng-mgr", holds supervisor.lock)
  |
  +-- spawns child: Engine (holds loop.lock)
        |
        +-- EventQueue (heapq, single loop)
              |-- ROUND_TICK   (every 60s: probe agents, scan logs, run due checks, evaluate RuleSet, execute Actions, update beat)
              |-- TIMED_FIRE   (at exact due_at of any Job, Monitor, or Schedule)
              |-- JOB_REAP     (every 5s while any JobRun is active: read exit files, check timeouts & PIDs, trigger wakes)
              |-- DASH_TICK    (every 1s when stdout is a TTY: render DashboardView from cached Snapshot)
              +-- LOG_CLEANUP  (daily: prune old job run logs)
```

How `Engine` stays fast and non-blocking:
1. Slow I/O (probing agents, scanning logs, running project checks, executing external `send` commands) runs outside the SQLite write lock. Parallel external `send` commands and project checks use short-lived worker threads joined before the round closes.
2. Hosted `Job` processes run detached in their own session (`start_new_session=True`), never blocking the event queue.
3. Dashboard rendering reads from `Engine`'s cached in-memory `Snapshot` (refreshed after every round and every 2s via `ReadOnlySnapshotDb` if CLI commands modified the DB). Any rendering error is caught, logged once, and shown in the top banner without touching the engine loop.
4. `Engine` wakes immediately between 60s rounds whenever a `TIMED_FIRE`, `JOB_REAP`, or `DASH_TICK` event is due, sleeping with `select` on `stdin` (so `q` exits a standalone `eng dash` cleanly while `eng run` ignores `q` and exits only on `SIGINT`/`SIGTERM`).

### 7.2 ActionExecutor (`engine/executor.py`)

`ActionExecutor` is the ONLY place where rule decisions produce side effects:
1. Persists `EmitNotice`, `EmitCheckin`, `SkipCheckin`, `UpdateReservations`, `UpdateP1Busy`, `UpdateBottlenecks`, `UpdateWaitHistory`, `MarkOutClearDone`, `ClearExpiredMachineHolds`, `DropBusyBatch`, and `LogDiagnostic` in a single `UnitOfWork`.
2. Executes `DeliverAction`:
   - Re-checks `mode == live`, pane stability, `out` flag, `never_type`, once-per-task-or-clear guard, and task state under the `UnitOfWork` write lock right before acting.
   - For `ClaudeAgent`: calls `agent.deliver(fixed_line, before_commit=record_and_commit)` while holding the DB lock so `notice.typed`, handoff consumption, and `message` rows commit BEFORE Enter is pressed.
   - For `AgyAgent`: prepares the send under the lock, runs `send`/`answer_send`/`restart` outside the lock in parallel worker threads, and records the result in a follow-up `UnitOfWork`.
3. Executes `WakeLeadAction`: verifies lead pane is still idle and not owned by a member, commits `lead_woke_at` before Enter, and types the single fixed `eng wait` reminder.
4. Executes `FireTimed`: delegates to `JobRunner`, `LogScanner`, or `Schedule` wake delivery.

### 7.3 Self-Healing Architecture (Self-Healing Part B)

1. **Supervisor watchdog (`engine/supervisor.py`)**:
   - `eng run` starts `Supervisor` in the foreground of tmux window `eng-mgr`.
   - `Supervisor` acquires `supervisor.lock`, starts `Engine` as a child process sharing the terminal TTY, and polls every 15 seconds.
   - Restart triggers: child exited with any code (except intentional clean stop via `SIGINT`/`SIGTERM`), child crashed, or `engine_state.beat_at` (also mirrored to a tiny atomic `heartbeat` file so a locked DB never causes a false stall) has not advanced for **180 seconds (3 minutes)** while `mode != off`.
   - On stall: sends `SIGTERM`, waits 5s, sends `SIGKILL`, resets terminal escape modes (`\x1b[?7h\x1b[?25h\x1b[?1049l`).
   - **Backoff**: if the child runs for less than 60s before failing, wait doubles: `2s -> 4s -> 8s -> 16s -> 32s -> 60s` cap. Running healthy for >= 5 min resets backoff to `2s`.
   - **Visibility**: every restart appends a timestamped line to `loop.log` and records `(at, reason, count)` in `engine_state` (or `supervisor_restarts`), which `DashboardView` displays in the header and lead panel.
2. **Dead-supervisor self-repair (`Supervisor.ensure_running`)**:
   - Every normal CLI command (`next`, `report`, `status`, `add`, `edit`, `answer`, `wait`, `job`, etc.) runs a fast non-blocking check (< 10 ms):
     - Skips if `mode == off`, if `ENG_NO_AUTOSTART=1` (used in unit tests), or if `team.json` does not exist yet.
     - Checks `heartbeat` age (`<= 180s`) and tries a non-blocking lock probe on `supervisor.lock` / `loop.lock`.
     - If dead, calls `Tmux.ensure_window("eng-mgr", cmd)` on `meta.tmux`: reuses an existing `eng-mgr` window if its pane is at an idle shell, or creates window `eng-mgr` once. Never opens a second window. The `flock` lock guarantees at most one supervisor and one engine ever run.
     - No `launchd`, no login items, no cron outside `eng`.
3. **Fault isolation inside `Engine`**:
   - Each round wraps probing, DB transactions, rule evaluation, and action execution in fault boundaries.
   - A locked or damaged DB, missing folder, missing tmux pane, or failing project check never exits `Engine`. The fault is logged to `loop.log` and recorded as a `NOW` notice (or held in `Engine`'s fault banner if SQLite itself cannot be written until it recovers).
4. **Crash-safe recovery from stored state**:
   - On `Engine` startup, `Engine.recover()` loads all open tasks, `LogMonitor` byte offsets, `Task` start times, `Reservation`s, `Notice.typed_at` marks, and active `JobRun` rows.
   - Nothing is typed twice because `notice.typed` committed before Enter.
   - Running hosted jobs survive `Engine` restart and are re-adopted by `JobRunner.reconcile()`.
5. **Cleared-context and stuck-idle member recovery**:
   - When a member's context was cleared while it still owns a running main task OR a running side task, `MemberWorkRule` detects the unread `"Your context was cleared..."` message (or new `session_id`) with an active task and emits `NEXT` so the member immediately gets its task back.
   - When a member stays idle with a running task (and no open `QUESTION`, no `hold`, no active `LogMonitor`), `MemberWorkRule` reminds at 2 min, alerts the lead `NOW` at 5 min, and repeats the `NEXT` reminder on a bounded cadence (every 10 min, keyed by retry bucket) instead of giving up permanently after one try, while still respecting `never_type`.

### 7.4 Hosted Jobs, Monitors, and Schedules (`engine/job_runner.py`, `engine/job_shim.py`)

#### What to run (`Payload`)
- `Command(argv)`: one-line command (`eng job run -- cargo test -j 4`).
- `Script(body, interpreter)`: stdin script stored in `job.script_body`, materialized to `<team_dir>/jobs/<job_id>/script` (`0700`) before launch.
- `ScriptFile(path, args, initial_sha256, initial_mtime)`: path to an executable or shebang script (`.sh`, `.py`, etc.). Before each launch, `JobRunner` stats and hashes the file:
  - Missing file -> run fails immediately (`exit_code = -1`, `error = "script file missing"`), no process spawned, wakes owner.
  - Changed file (SHA-256 differs from stored hash) -> runs the current file, records `file_changed = True` and updates `last_sha256` in `job_run`.

#### When (`Trigger`) and Downtime Rules
- `RunNow`, `AtTime`, `AfterDelay`, `EveryInterval(interval, until, max_runs)`, `DailyAt(HH:MM, until, max_runs)`.
- **Still running at next tick**: `Job.fire()` records a `JobRun(skipped=True)` and advances `next_run_at`. Never two runs of the same job at once.
- **Down at scheduled time**:
  - One-time (`AtTime` / `AfterDelay`): runs once late and sets `JobRun.late = True` (shown in history and wake message).
  - Repeating (`EveryInterval` / `DailyAt`): runs once immediately (not once per missed interval) and advances `next_run_at` strictly past `now`.

#### Process Survival, Shell Gate, Cancellation, Machine Lease, and Cleanup
- **Detached execution (`job_shim.py`)**: `JobRunner` spawns `python3 -m engine.job_shim <run_meta.json>` with `start_new_session=True` so the job has its own process group (`pgid == pid`) and survives `Engine` crashes or restarts.
- **Same user and shell gate**: `job_shim.py` runs as the same OS user as the team and wraps execution through `ShellGate` (`meta.shell_gate` in `team.json`). If the shell gate refuses the command, `job_shim.py` exits non-zero, records `refused_by_gate = True`, and wakes the owner with the exit code and log path. A job is never a way around a refused command.
- **Timeout and cancel**: `job_shim.py` enforces `job.timeout` (default 30 min, configurable via `--timeout` and `limits.job_timeout_minutes`). On timeout or `eng job cancel ID`, `os.killpg(pgid, SIGTERM)` followed after 2s by `SIGKILL` ends the job and every child it started, and nothing else.
- **Exit handoff & restart re-adoption**: `job_shim.py` writes stdout+stderr to `<team_dir>/jobs/<job_id>/<run_id>.log` and atomically writes `<run_id>.exit.json` (`rc`, `ended_at`, `timed_out`, `refused_by_gate`) in a `finally` block. On restart, `JobRunner.reconcile()` checks each `RUNNING` `job_run`: reads `.exit.json` if present, verifies `pid_alive(pid)` + `proc_start` match if still running, or marks crashed if gone.
- **Machine lease**: a job with `--machine M` acquires a `Lease(holder_kind="job", holder_id=job.id, until=now + timeout)` through `MachineRepo` before launching and releases it on finish/cancel. If `M` is in use, held, or busy, the job enters `JobState.WAITING_MACHINE` and retries on each round or machine release.
- **Wake delivery (`WakePolicy`)**: `ALWAYS`, `ON_FAIL`, `ON_MATCH(pattern)`, `NEVER`. Wake text carries `job_id`, `exit_code`, and `log_path`. If owner is a member, delivered via member message + fixed wake line (never typing over user input). If owner is the lead or has left the team, delivered as a lead notice.
- **Log retention**: `JobRunner.cleanup_logs()` keeps the newest `limits.job_logs_keep` (default 20) run logs per job and removes logs of terminal jobs older than 7 days.

---

## 8. Views and Commands (`eng/views/`, `eng/cli/`)

### 8.1 Views on One Snapshot (`eng/views/`)

All human-facing and JSON outputs render from the same read-only `Snapshot` built by `SnapshotBuilder`:

| View Class | Used By | Purpose |
|---|---|---|
| `SnapshotBuilder` | `Engine`, `StatusCmd`, `DashCmd` | Builds a read-only `Snapshot` from `UnitOfWork` or `ReadOnlySnapshotDb`. |
| `TerminalCells` | `DashboardView` | Unicode width calculation (`clean`, `cells`, `cut`, `line`, `ago`, `share`, `panel`, `column`, `painted`, `plain`). Keeps the 2-cell emoji rule (`east_asian_width == 'W'`, no `\ufe0f`). |
| `DashboardView` | `Engine` (embedded in `eng-mgr`) and `DashCmd` (`eng dash`) | Full-screen TUI with `HeaderBar` (including restart status if any), `LeadPanel`, `MembersPanel`, `TasksPanel`, `MachinesPanel`, `JobsPanel` (owner, what, next time, last result), and `TypedPanel`. Wraps `ScreenState` for fault banners and log-once error reporting. |
| `StatusTextView` | `StatusCmd` | Plain-text `eng status` output (members, tasks, machines, active jobs). |
| `StatusJsonView` | `StatusCmd --json` | Machine-readable JSON preserving existing keys plus `"jobs"`. |
| `TaskDetailView` | `ShowCmd`, `NextCmd`, `AddCmd`, `EditCmd` | Renders task description, report commands, quiet/state-file hints, and audit history. |
| `StatsView` | `StatsCmd` | Renders `StatsReport` table (worked/waited/free/done/notices per hour). |
| `CheckinView` | `CheckinRule` | Formats the <= 15-line consolidated lead notice (`decide`, `give work`, `know`, `idle-ok/out`, `self`). |
| `NoticeFormatter` | `LeadWaiter`, `AuditLogRepo` | Formats one-line notices (`line_of`) and the <= 10-line `eng wait` summary (`short`). |

### 8.2 One Class per Command (`eng/cli/`)

`CliApp` discovers registered `Command` subclasses, builds `argparse`, resolves `TeamFolder` and caller identity (`--from` or `$TMUX_PANE`), calls `Supervisor.ensure_running()` (unless `init`, `config`, `run`, `dash`, or `mode off`), runs `cmd.execute(ctx, args)`, and turns `DomainError` into `NOT DONE: <msg>`.

| Command Class | CLI Syntax | Notes |
|---|---|---|
| `InitCmd` | `eng init` | Creates team folder and `.gitignore`. |
| `ConfigCmd` | `eng config [FILE \| -]` | Validates via `ConfigValidator`, writes atomically, remembers tmux server. |
| `NextCmd` | `eng next [--task N]` | Assigns/presents task via `Team.assign_next()`, consumes ended log waits. |
| `ReportCmd` | `eng report TASK STATE LINE [--file F] [--keep] [--escalate]` | Calls `Task.report()`, handles look creation/return, offers next task unless over context limit. |
| `SaveCmd` | `eng save [--file F]` | Records `Handoff` for current member. |
| `LaterCmd` | `eng later [TASK HH:MM\|now --file F]` | Defers task via `Task.defer()`, creates wake `Schedule`, records handoff for clear. |
| `StopCmd` | `eng stop` | Prints timed-task safe-stop instructions for reserved member. |
| `EndWaitCmd` | `eng end-wait` | Prints instructions to end timers/background commands before clear. |
| `UntilCmd` | `eng until TASK --file LOG --match TEXT --by HH:MM` | Creates a one-shot `LogMonitor` attached to `TASK`. |
| `TakeCmd` | `eng take MACHINE TASK HH:MM` | Leases machine via `Machine.lease_to()`. |
| `FreeCmd` | `eng free MACHINE [--force]` / `eng free TASK WHY` | Releases machine lease or calls `Task.hand_back()`. |
| `AddCmd` | `eng add TITLE --kind K ...` | Creates a validated `Task` in `TaskQueue`. |
| `EditCmd` | `eng edit TASK ...` | Applies validated edits and state transitions via `Task.edit()`. |
| `AnswerCmd` | `eng answer TASK TEXT [--file F]` | Calls `Task.answer()`, immediately starts task if member & machine are free. |
| `OutCmd` | `eng out MEMBER [WHY] [--keep-context]` | Calls `Member.mark_out()` / `clear_out()`. |
| `IdleOkCmd` | `eng idle-ok MEMBER [--until HH:MM WHY \| --off]` | Calls `Member.mark_idle_ok()` / `clear_idle_ok()`. |
| `HoldMachineCmd` | `eng hold-machine MACHINE [WHY --until HH:MM \| --off]` | Calls `Machine.hold_for_lead()` / `release_hold()`. |
| `TeamCmd` | `eng team plan\|apply\|back [FILE]` | Plans/applies/reverts member renames, removals, and tmux window moves. |
| `ModeCmd` | `eng mode live\|dry\|off` | Switches `LoopMode`, verifies paths and tmux server on `live`. |
| `StatusCmd` | `eng status [--json] [--last N]` | Renders `StatusTextView`, `StatusJsonView`, or `rounds.log` tail. |
| `ShowCmd` | `eng show TASK` | Renders `TaskDetailView`. |
| `StatsCmd` | `eng stats [--hours N]` | Computes and renders `StatsView`. |
| `DashCmd` | `eng dash` | Standalone read-only `DashboardView` in any terminal. |
| `WaitCmd` | `eng wait [--json]` | Runs `LeadWaiter`, prints <= 10 lines, marks only shown notices told. |
| `NoticesCmd` | `eng notices [--json]` | Prints unread lead notices at once, marks them read, resets lead-wake retries, and exits immediately. |
| `RunCmd` | `eng run [--rounds N]` | Runs `Supervisor` (or single-process `Engine` directly when `--rounds N` is passed in tests). |
| `JobCmd` | `eng job run\|list\|show\|log\|pause\|resume\|cancel ...` | Manages hosted background `Job`s (`--file`, `--stdin`, `-- <cmd>`, `--at`, `--in`, `--every`, `--daily`, `--until`, `--max-runs`, `--wake`, `--cwd`, `--timeout`, `--machine`). |
| `MonitorCmd` | `eng monitor add\|list\|pause\|resume\|cancel ...` | Manages standalone `LogMonitor` and `CommandMonitor` items. |
| `ScheduleCmd` | `eng schedule add\|list\|pause\|resume\|cancel ...` | Manages standalone `Schedule` items that fire a job or wake a member/lead. |

Improved `eng job` subcommand grammar:
```text
eng job run [--name LABEL] [--cwd DIR] [--timeout 30m] [--machine M]
            [--at HH:MM | --in 20m | --every 10m | --daily 02:00]
            [--until HH:MM] [--max-runs N]
            [--wake always|fail|never | --wake-match TEXT]
            (--file PATH [-- ARGS...] | --stdin | -- CMD [ARGS...])
eng job list [--all]
eng job show ID
eng job log ID [--run N] [--tail 50]
eng job pause ID | resume ID | cancel ID
```
Note: `--wake-match TEXT` avoids argparse ambiguity between a 1-arg `--wake fail` and a 2-arg `--wake match "FAILED"` (while still accepting `--wake match TEXT` as an alias for convenience).

---

## 9. Design Patterns: Used vs Left Out

### Patterns Used (and Why)

| Pattern | Where Used | Concrete Payoff |
|---|---|---|
| **Rich Domain Model + Value Objects** | `domain/` (`Task`, `Member`, `Machine`, `Team`, `Timestamp`, `Lease`, `Quota`, `ContextSize`) | Enforces every invariant in one place. Eliminates loose dicts and lets the entire domain run in memory without SQLite, files, or tmux. |
| **Explicit State Machine** | `Task`, `Job`, `Notice` | Only entity methods transition state. Illegal transitions raise `InvalidTransition` at the point of call instead of corrupting rows. |
| **Repository + Unit of Work** | `store/` (`Database`, `UnitOfWork`, 7 repos) | Confines all SQL to one package. Guarantees one `BEGIN IMMEDIATE` transaction across `eng.db` and shared `machines.db`. |
| **Adapter + Strategy (`Agent`)** | `agents/` (`Agent` ABC -> `ClaudeAgent`, `AgyAgent`, `FakeAgent`) | Uniform interface for probing and action delivery across Claude Code, external tools, and pure in-memory tests. |
| **Polymorphic Composition (`Timed`, `Payload`, `Trigger`, `WakePolicy`)** | `domain/timed.py` | Combines 3 payload types, 5 trigger types, and 4 wake modes orthogonally with small single-purpose classes and zero combinatorial explosion. |
| **Rule Engine + CQS** | `rules/` (`Rule.evaluate(Snapshot) -> list[Action]`) + `ActionExecutor` | Breaks the 191-line `of_member` and 115-line `decide_notify` into small, pure, independently testable rules. All side effects happen in one auditable place. |
| **Single-Loop Event Queue (Reactor)** | `engine/queue.py`, `engine/engine.py` | One process and one `heapq` clock drive rounds, timers, monitors, schedules, hosted jobs, and dashboard ticks. No duplicate loops. |
| **Command Pattern** | `cli/` (one `Command` class per subcommand) | Replaces the 153-line `parser()` + `do()` switchboard with small, isolated command classes. |
| **Read-Model / Snapshot Projection** | `views/` (`Snapshot` -> `StatusTextView`, `StatusJsonView`, `DashboardView`) | One read path feeds every display. `eng dash` and `eng status` can never drift on what "working" or "free" means. |
| **Supervisor Pattern** | `engine/supervisor.py` | Keeps restart, stall-detection, and backoff logic outside `Engine` so a wedged or crashed engine is reliably recovered in window `eng-mgr`. |

### Patterns Left Out (and Why)

| Pattern Left Out | Why It Earns Nothing Here |
|---|---|
| **Event Bus / Pub-Sub Broker** | Single process with direct `Rule -> Action -> ActionExecutor` flow. A bus only hides control flow and complicates debugging. |
| **ORM / Active Record** | Stdlib only, ~20 small SQLite tables, explicit `ATTACH` and `BEGIN IMMEDIATE` semantics. Handwritten SQL in repositories is simpler, faster, and transparent. |
| **Dependency Injection Container** | Plain constructor injection wired in one 30-line `AppContext` factory is easy to read and statically traceable. |
| **Abstract Factory Hierarchy** | One 10-line `AgentFactory.build()` function is enough. |
| **AsyncIO** | `sqlite3` is synchronous, rounds run every 60s, and subprocesses are small. One `heapq` loop + bounded worker threads for parallel checks/sends is much simpler than viral `async/await`. |
| **Singleton / Module Globals** | Globals like `loop.ME`, `eng._warned_free_ok`, and mutating `os.environ["ENG_DIR"]` make tests brittle. Explicit instances (`TeamFolder`, `LeadWaiter`, `Engine`) are cleaner. |
| **Visitor / Mediator** | Direct methods on `Team`, `Task`, `Member`, and `Rule` classes already express every collaboration clearly. |

---

## 10. Function Mapping Table (All 254 Functions/Methods on `wake-lead-1161`)

Every function and method across today's seven files maps to a specific target class/method or to `deleted`. (Legacy functions from the prior `wake-lead-1161` commit that moved into `lead_wake.py` are also listed.)

### 10.1 `eng/eng.py` (91 functions + `No`)

| Today's Function | Target Class / Method (or `deleted`) |
|---|---|
| `No` | `domain.errors.DomainError` |
| `folder` | `store.db.TeamFolder.resolve` |
| `warn_free_ok` | `store.team_repo.TeamRepo.warn_removed_free_ok` |
| `team` | `store.team_repo.TeamRepo.load_config` |
| `faults` | `domain.config.ConfigValidator.validate` |
| `missed` | `domain.config.ConfigValidator.validate_open_work` |
| `names_in` | `domain.config.TeamConfig.known_who_names` |
| `called` | `domain.team.Team.called` |
| `whose` | `domain.team.Team.resolve_member` |
| `lead_only` | `domain.team.Team.require_lead` |
| `init` | `cli.admin.InitCmd.execute` |
| `config` | `cli.admin.ConfigCmd.execute` |
| `write` | `store.team_repo.TeamRepo.write_config` |
| `out` | `cli.admin.OutCmd.execute` + `Member.mark_out` / `clear_out` |
| `idle_ok` | `cli.admin.IdleOkCmd.execute` + `Member.mark_idle_ok` / `clear_idle_ok` |
| `hold_machine` | `cli.admin.HoldMachineCmd.execute` + `Machine.hold_for_lead` / `release_hold` |
| `data` | `store.db.Database.unit_of_work` |
| `tidy` | `store.db.Database._relocate_folder_leases` |
| `col` | `deleted` (replaced by typed Repository queries) |
| `note` | `store.engine_repo.AuditLogRepo.append` |
| `hm` | `domain.values.Timestamp.format_hm` |
| `get` | `store.task_repo.TaskRepo.get` |
| `put` | `deleted` (replaced by `Task` methods + `TaskRepo.save`) |
| `insert` | `store.task_repo.TaskRepo.insert` |
| `clock` | `domain.values.ClockTime.parse` + `next_after` |
| `quiet_window` | `domain.values.QuietWindow.parse` |
| `wait_time` | `domain.values.ClockTime.parse_wait_line` |
| `in_use` | `store.machine_repo.MachineRepo.load_leases` |
| `held` | `store.machine_repo.MachineRepo.leases_for_task` |
| `no_machine` | `domain.machine.Machine.is_available` + `Team.machine_group_limit_hit` |
| `hold` | `domain.machine.Machine.lease_to` + `MachineRepo.save_lease` |
| `blocked` | `domain.queue.TaskQueue.blocked_reason` |
| `names` | `deleted` (loaded as `Task.only_who`, `never_who`, `look_by_who`) |
| `not_for` | `domain.member.Member.not_for` |
| `misfit` | `domain.member.Member.misfit` |
| `rest_until` | `domain.member.Member.is_resting` |
| `record_rest` | `domain.member.Member.record_rest` |
| `answered_own_task` | `domain.task.Task.answered_for` |
| `rest_reason` | `domain.member.Member.rest_reason` |
| `member_free` | `domain.member.Member.is_free` |
| `preferred_free` | `domain.team.Team.preferred_free_reason` |
| `pick` | `domain.queue.TaskQueue.pick_for` |
| `running` | `domain.member.Member.main_task_id` (property on `Member`) |
| `side_running` | `domain.member.Member.side_task_id` (property on `Member`) |
| `last_task` | `store.engine_repo.AuditLogRepo.last_task_for` -> `Member.last_task_id` |
| `continues_work` | `domain.member.Member.continues` |
| `start` | `domain.task.Task.start` + `Team.start_task` |
| `messages` | `store.team_repo.TeamRepo.pop_messages` |
| `message` | `store.team_repo.TeamRepo.add_message` |
| `stopped` | `views.task_detail.TaskDetailView.format_stopped` |
| `is_look` | `domain.task.Task.is_look` |
| `present` | `views.task_detail.TaskDetailView.format_assignment` |
| `ask` | `domain.team.Team.check_explicit_pick` |
| `consume_untils` | `store.timed_repo.TimedRepo.consume_ended_log_monitors` |
| `give` | `domain.team.Team.assign_next` + `cli.work.NextCmd.execute` |
| `command` | `cli.context.CliContext.build_command` |
| `describe` | `views.task_detail.TaskDetailView.describe` |
| `next_task` | `cli.work.NextCmd.execute` |
| `checked` | `domain.task.Report.validate_text` + `CliContext.validate_file` |
| `store` | `store.task_repo.TaskRepo.add_report` |
| `report` | `cli.work.ReportCmd.execute` + `Task.report` |
| `over_limit` | `domain.member.Member.over_context_limit` |
| `settle` | `domain.task.Task.report` + `Team.apply_report_outcome` |
| `still` | `domain.team.Team.active_or_none` |
| `drop_until` | `store.timed_repo.TimedRepo.cancel_task_log_monitor` |
| `later` | `cli.work.LaterCmd.execute` + `Task.defer` + `Schedule` |
| `stop_msg` | `cli.work.StopCmd.execute` |
| `end_wait_msg` | `cli.work.EndWaitCmd.execute` |
| `until` | `cli.work.UntilCmd.execute` (creates `LogMonitor`) |
| `take` | `cli.machine.TakeCmd.execute` + `Machine.lease_to` |
| `free` | `cli.machine.FreeCmd.execute` + `Machine.release` |
| `free_task` | `cli.machine.FreeCmd.execute` + `Task.hand_back` |
| `answer` | `cli.tasks.AnswerCmd.execute` + `Task.answer` |
| `change` | `cli.tasks.AddCmd.execute` / `EditCmd.execute` + `Task.edit` |
| `known` | `domain.config.TeamConfig.validate_refs` |
| `new_state` | `domain.task.Task.edit` (state transition validation) |
| `set_lists` | `domain.queue.TaskQueue.has_cycle` + `TaskRepo.save` |
| `show` | `cli.views_cmd.ShowCmd.execute` + `TaskDetailView.show` |
| `status` | `views.snapshot_builder.SnapshotBuilder.build` |
| `spans` | `domain.team.Team.compute_stats` (interval builder) |
| `union` | `domain.values.TimeInterval.merge` |
| `cut` | `domain.values.TimeInterval.subtract` |
| `stats` | `cli.views_cmd.StatsCmd.execute` + `StatsView.render` |
| `screen` | `views.status_text.StatusTextView.render` |
| `me` | `cli.context.CliContext.resolve_caller` |
| `words` | `cli.parsing.parse_csv_words` |
| `numbers` | `cli.parsing.parse_csv_ints` |
| `whole` | `cli.parsing.parse_whole_int` |
| `parser` | `cli.app.CliApp.build_parser` |
| `do` | `cli.app.CliApp.dispatch` |
| `as_json` | `views.status_json.StatusJsonView.render` |
| `main` | `cli.app.CliApp.main` |

### 10.2 `eng/loop.py` (106 functions, plus 5 moved to `lead_wake.py`)

| Today's Function | Target Class / Method (or `deleted`) |
|---|---|
| `line` | `domain.values.FixedLine.build` |
| `look` | `agents.base.Agent.probe` |
| `asked` | `agents.agy.AgyAgent._probe_state_cmd` |
| `sessions` | `agents.transcript.TranscriptReader.list_sessions` |
| `tops` | `agents.transcript.TranscriptReader.top_sessions` |
| `pin` | `domain.values.SessionPin.from_session` |
| `needs_pane` | `domain.config.MemberConfig.needs_pane` |
| `numbered` | `domain.config.MemberConfig.uses_pane_number` |
| `signs` | `agents.locator.PaneLocator.scan_signs` |
| `placed` | `agents.locator.PaneLocator.locate` |
| `session_of` | `agents.claude.ClaudeAgent.current_session` |
| `claude` | `agents.claude.ClaudeAgent.probe` |
| `_is_compact_user` | `agents.transcript.TranscriptReader._is_compact_user` |
| `last_step` | `agents.transcript.TranscriptReader.read_last_step` |
| `mins` | `domain.values.Duration.format_mins` |
| `in_quiet_time` | `domain.values.QuietWindow.contains` |
| `judge` | `rules.ruleset.RuleSet.evaluate_all` |
| `notice` | `domain.notice.Notice` constructor |
| `_nogo_urgent` | `domain.task.Task.is_nogo_urgent` |
| `of_reports` | `rules.reports.ReportRule.evaluate` |
| `of_p1_busy` | `rules.machines.P1BusyMachineRule.evaluate` |
| `of_timed_machine` | `rules.machines.TimedMachineBlockRule.evaluate` |
| `of_time` | `rules.time_rules.OvertimeRule.evaluate` |
| `of_bottleneck` | `rules.queue_rules.BottleneckRule.evaluate` |
| `never_type` | `rules.member_work.TypingGuard.check` |
| `answer_started` | `rules.snapshot.Snapshot.was_answer_started` |
| `group_cache_ttl` | `domain.config.Limits.cache_ttl_for` |
| `group_idle_limit` | `domain.config.Limits.idle_context_for` |
| `cache_left` | `domain.values.AgentSnapshot.cache_left` |
| `can_type_ctx` | `domain.member.Member.can_type_context` |
| `uses_send` | `domain.member.Member.uses_send` |
| `external_clear_blocked` | `domain.member.Member.external_clear_blocked` |
| `_blocked_except_time` | `domain.queue.TaskQueue.blocked_except_time` |
| `_can_reserve` | `rules.timed_prep.TimedReservationRule._can_reserve` |
| `prepare_timed` | `rules.timed_prep.TimedReservationRule.evaluate` |
| `direct_clear_report` | `rules.member_ctx.MemberContextRule._direct_clear_report` |
| `keeps_context` | `rules.member_ctx.MemberContextRule._keeps_context` |
| `_end_wait_at` | `rules.snapshot.Snapshot.last_end_wait_at` |
| `_asked_after_save` | `rules.member_ctx.MemberContextRule._asked_after_save` |
| `save_problem` | `rules.member_ctx.MemberContextRule._save_problem` |
| `may_clear` | `rules.member_ctx.MemberContextRule._may_clear` |
| `_defer_task` | `engine.executor.ActionExecutor._defer_task` + `Task.defer` |
| `_emit_clear` | `rules.member_ctx.MemberContextRule._emit_clear` |
| `of_out_member` | `rules.member_ctx.OutMemberClearRule.evaluate` |
| `of_member` | Split across `MemberHealthRule`, `MemberTimerRule`, `MemberContextRule`, `MemberRenameRule`, `MemberUntilRule`, `MemberWorkRule` |
| `ps_secs` | `agents.process.ProcessTable.parse_etime` |
| `find_queues` | `agents.process.ProcessTable.find_lockf_queues` |
| `of_jams` | `rules.jams.JamRule.evaluate` |
| `coming_free_soon` | `domain.queue.TaskQueue.coming_free_soon` |
| `free_timings` | `domain.config.Limits.free_timings` |
| `idle_ok_state` | `store.team_repo.TeamRepo.load_idle_ok` + `IdleOk.is_expired` |
| `clear_idle_ok` | `domain.member.Member.clear_idle_ok` + `TeamRepo.save_member` |
| `machine_holds_state` | `store.machine_repo.MachineRepo.load_holds` + `MachineHold.is_expired` |
| `clear_machine_hold` | `domain.machine.Machine.release_hold` + `MachineRepo.delete_hold` |
| `of_machine_holds` | `rules.machines.MachineHoldRule.evaluate` |
| `_drop_busy_batch` | `store.notice_repo.NoticeRepo.drop_busy_batch` |
| `drop_busy_notices` | `store.timed_repo.TimedRepo.clear_busy_seen` + `NoticeRepo.drop_busy_batch` |
| `away_line` | `views.checkin.CheckinView.format_away_line` |
| `busy_with_work` | `domain.member.Member.is_busy_with_work` |
| `waits_for_task` | `domain.task.Task.waits_for` |
| `deferred_tasks_summary` | `domain.queue.TaskQueue.deferred_summary` |
| `actionable_tasks` | `domain.queue.TaskQueue.actionable_for` |
| `member_free_within` | `domain.member.Member.free_within` |
| `of_idle_ok_tasks` | `rules.checkin.CheckinRule._idle_ok_hints` |
| `free_members_info` | `rules.checkin.CheckinRule._free_members` |
| `no_fit` | `views.status_text.StatusTextView.short_no_fit` |
| `plain` | `domain.member.Member.plain_status` |
| `unblock_hint` | `domain.queue.TaskQueue.unblock_hint` |
| `assignable_ready_count` | `domain.queue.TaskQueue.assignable_ready_count` |
| `thin_list_info` | `rules.checkin.CheckinRule._thin_list` |
| `free_lacks_decision` | `rules.checkin.CheckinRule._free_lacks_decision` |
| `collect_batch` | `engine.executor.ActionExecutor._collect_batch` |
| `decide_notify` | `rules.checkin.CheckinRule._decide` |
| `format_checkin` | `views.checkin.CheckinView.render` |
| `checkin` | `rules.checkin.CheckinRule.evaluate` |
| `log_round` | `store.engine_repo.AuditLogRepo.write_round_line` |
| `last_rounds` | `store.engine_repo.AuditLogRepo.read_last_rounds` |
| `shown` | `views.status_text.StatusTextView.member_display_name` |
| `line_of` | `views.notices.NoticeFormatter.format_one` |
| `log` | `store.engine_repo.AuditLogRepo.write_loop_log` |
| `value` | `deleted` (replaced by typed Repository methods; `loop` table dropped in v8) |
| `keep` | `store.notice_repo.NoticeRepo.insert_if_new` |
| `remember_tmux` | `store.engine_repo.EngineStateRepo.remember_tmux` |
| `scan_log` | `engine.log_scanner.LogScanner.scan` |
| `apply_untils` | `domain.timed.LogMonitor.apply_scan` + `TimedRepo.save_monitor` |
| `one_round` | `engine.engine.Engine.run_round` |
| `prepare_send` | `engine.executor.ActionExecutor._prepare_send` |
| `_run_cmd` | `agents.process.ProcessRunner.run_bounded` |
| `due_checks` | `domain.timed.CommandMonitor.due` |
| `check_input` | `engine.engine.Engine._build_check_payload` |
| `run_one_check` | `engine.engine.Engine._run_one_check` |
| `run_checks` | `engine.engine.Engine._run_due_checks` |
| `parse_check_output` | `domain.timed.CommandMonitor.parse_output` |
| `busy_resources` | `store.timed_repo.TimedRepo.fresh_busy_statuses` |
| `apply_checks` | `rules.checks.CheckNoticeRule.evaluate` |
| `invoke_send` | `agents.agy.AgyAgent._invoke_send` |
| `run_send` | `engine.executor.ActionExecutor._run_send` |
| `act` | `engine.executor.ActionExecutor._deliver_typed` |
| `save` | `cli.work.SaveCmd.execute` + `Member.record_handoff` |
| `run` | `engine.supervisor.Supervisor.run` + `engine.engine.Engine.run` |
| `same` | `engine.engine.Engine._lock_intact` |
| `mode` | `cli.admin.ModeCmd.execute` |
| `pid_alive` | `agents.process.ProcessTable.pid_alive` |
| `waiter_alive` | `store.notice_repo.NoticeRepo.is_waiter_alive` |
| `lead_waiting` | `store.notice_repo.NoticeRepo.lead_waiting_summary` |
| `lead_not_listening` | `views.snapshot_builder.SnapshotBuilder._lead_unheard` |
| `wake_lead` | `rules.lead_wake.LeadWakeRule.evaluate` + `ActionExecutor._wake_lead` |
| `wait` | `engine.waiter.LeadWaiter.wait` |
| `told` | `engine.waiter.LeadWaiter.mark_told` |
| `short` | `views.notices.NoticeFormatter.format_short` |
| `dead` | `views.notices.NoticeFormatter.dead_loop_warning` |

### 10.3 `eng/window.py` (13 functions)

| Today's Function | Target Class / Method (or `deleted`) |
|---|---|
| `tmux` | `agents.tmux.Tmux.run` |
| `server` | `agents.tmux.Tmux.server_id` |
| `seats` | `agents.process.ProcessTable.seats` |
| `carriers` | `agents.process.ProcessTable.carriers` |
| `title` | `agents.tmux.Tmux.set_member_titles` |
| `wanted` | `agents.tmux.Tmux._wanted_windows` |
| `moves` | `agents.tmux.Tmux.plan_moves` |
| `move` | `agents.tmux.Tmux.apply_moves` |
| `strip_dim` | `agents.guard.InputLineGuard.strip_dim` |
| `input_line` | `agents.guard.InputLineGuard.read_input_line` |
| `type_line` | `agents.guard.InputLineGuard.type_safely` |
| `parse_timer_line` | `agents.guard.InputLineGuard.parse_timer_line` |
| `screen_timer` | `agents.guard.InputLineGuard.screen_timer` |

### 10.4 `eng/shuffle.py` (9 functions + `Planned`)

| Today's Function | Target Class / Method (or `deleted`) |
|---|---|
| `Planned` | `deleted` (planning is pure in-memory via `Team.plan_shuffle`, no rollback exception needed) |
| `plan` | `cli.team_cmd.TeamCmd.plan` + `Team.plan_shuffle` |
| `apply` | `cli.team_cmd.TeamCmd.apply` + `Team.apply_shuffle` |
| `back` | `cli.team_cmd.TeamCmd.back` |
| `shuffle` | Split into `Team.plan_shuffle` (pure) and `TeamCmd.apply` (persists + moves windows) |
| `pins` | `agents.locator.PaneLocator.capture_pins` |
| `member` | `domain.shuffle_plan.ShufflePlan.describe_member_diff` |
| `leaves` | `domain.shuffle_plan.ShufflePlan.plan_departure` |
| `heard_of` | `domain.member.Member.heard_signature` |
| `news` | `domain.member.Member.consume_rename_news` |

### 10.5 `eng/type_line.py` (1 function)

| Today's Function | Target Class / Method (or `deleted`) |
|---|---|
| `stop` | `eng/type_line.py` thin entrypoint calling `PaneLocator`, `AgyAgent`, and `InputLineGuard` |

### 10.6 `eng/dash.py` (23 functions + `Screen` with 2 methods)

| Today's Function | Target Class / Method (or `deleted`) |
|---|---|
| `clean` | `views.cells.TerminalCells.clean` |
| `cells` | `views.cells.TerminalCells.cells` |
| `cut` | `views.cells.TerminalCells.cut` |
| `line` | `views.cells.TerminalCells.line` |
| `ago` | `domain.values.Duration.format_short` |
| `copied` | `store.db.ReadOnlySnapshotDb` |
| `snapshot` | `views.snapshot_builder.SnapshotBuilder.build_readonly` |
| `group` | `views.dashboard.TasksPanel.classify` |
| `lead_part` | `views.dashboard.LeadPanel.render` |
| `members_part` | `views.dashboard.MembersPanel.render` |
| `tasks_part` | `views.dashboard.TasksPanel.render` |
| `machines_part` | `views.dashboard.MachinesPanel.render` |
| `typed_part` | `views.dashboard.TypedPanel.render` |
| `share` | `views.cells.TerminalCells.share` |
| `panel` | `views.cells.TerminalCells.panel` |
| `column` | `views.cells.TerminalCells.column` |
| `header` | `views.dashboard.HeaderBar.render` |
| `picture` | `views.dashboard.DashboardView.render` |
| `painted` | `views.cells.TerminalCells.painted` |
| `plain` | `views.cells.TerminalCells.plain` |
| `Screen.__init__` | `views.dashboard.ScreenState.__init__` |
| `Screen.lines` | `views.dashboard.ScreenState.lines` |
| `watch` | `views.dashboard.TerminalLoop.run` (for standalone `eng dash`) |
| `keys_quiet` | `views.dashboard.TerminalLoop.keys_quiet` |
| `beside` | `deleted` (`Engine` renders `DashboardView` directly in window `eng-mgr`; no second dash process) |

### 10.7 `eng/lead_wake.py` (9 methods on `LeadWake`)

| Today's Method | Target Class / Method (or `deleted`) |
|---|---|
| `LeadWake.pid_alive` | `agents.process.ProcessTable.pid_alive` |
| `LeadWake.waiter_alive` | `store.notice_repo.NoticeRepo.is_waiter_alive` |
| `LeadWake.waiting_notices` | `store.notice_repo.NoticeRepo.lead_waiting_summary` |
| `LeadWake.due` | `rules.lead_wake.LeadWakeRule.is_due` |
| `LeadWake.status` | `views.snapshot_builder.SnapshotBuilder._lead_wake_status` |
| `LeadWake.read_notices` | `cli.wait_cmd.NoticesCmd.execute` + `NoticeRepo.unread_for_lead` |
| `LeadWake.mark_read` | `store.notice_repo.NoticeRepo.mark_told_and_reset_wake` |
| `LeadWake._lead_order` | `rules.lead_wake.LeadWakeRule._lead_order` |
| `LeadWake.step` | Split into `rules.lead_wake.LeadWakeRule.evaluate` and `ActionExecutor._wake_lead` |

Total mapped on `wake-lead-1161` (`9cd7825`): 91 (`eng.py`) + 106 (`loop.py`) + 13 (`window.py`) + 9 (`shuffle.py`) + 1 (`type_line.py`) + 25 (`dash.py`) + 9 (`lead_wake.py`, including `_lead_order`) = **254 functions/methods** plus `No` and `Planned`.

---

## 11. The Way There (Step-by-Step Migration Plan)

Every step is one bounded job of at most 2 hours. Every step keeps the full test suite green and live `eng.db` data usable. Old code is **deleted at the end of its step**, never kept beside the new code.

### Where Self-Healing and Hosted Jobs Land
- **Steps 0 to 9** build the clean OOD foundation and delete all spaghetti code (`loop.py`, `window.py`, `shuffle.py`, `dash.py`, and the monolith inside `eng.py`).
- **Step 10** builds **Self-Healing (Part B)** cleanly on top of `Engine` and `Tmux`: `Supervisor`, heartbeat stall restarts with backoff, CLI `ensure_running()` in window `eng-mgr`, engine fault isolation, and cleared/idle task recovery.
- **Steps 11 and 12** build **Hosted Monitors, Schedules, and Jobs** cleanly on top of `Timed` and `Engine`'s single `EventQueue`, with zero throwaway work and zero duplicate loops.

### Step List

| Step | Job (<= 2h) | What Is Built | Old Code Deleted | Live Data / Test Check |
|---:|---|---|---|---|
| **0** | Baseline + arch guardrails | Start from `wake-lead-1161` merged to `main`. Add `tests/test_arch.py` with ratchet checks (stdlib-only, layer rules, SQL/cycle/length gates tightened in later steps). | None | All 27 test files green. |
| **1** | Domain values, enums, and errors | Create `domain/errors.py` and `domain/values.py` (`TaskState`, `ReportKind`, `NoticeMark`, `ActionKind`, `LoopMode`, `AgentState`, `Timestamp`, `Duration`, `ClockTime`, `QuietWindow`, `ContextSize`, `Quota`, `Lease`, `FixedLine`, etc.). Add pure unit tests. | Delete `No`, `clock`, `hm`, `quiet_window`, `wait_time`, `mins`, `whole`, `words`, `numbers`, `line` from `eng.py`/`loop.py`. | No DB change. All tests green. |
| **2** | Store `Database`, `UnitOfWork`, and v7 migration | Create `store/db.py` (`TeamFolder`, `Database`, `UnitOfWork`, `ReadOnlySnapshotDb`) and `store/migrations.py`. Add migration **v7**: creates typed tables for all 43 `loop` keys and copies existing live `loop` rows into them in one transaction. | Delete `eng.data()`, `SCHEMA`, `UPGRADE`, `tidy()`, `dash.copied()`. | Live v6 `eng.db` auto-upgrades to v7 with zero data loss. Update the 5 `VERSION` assertions; add v6->v7 migration test. |
| **3** | Repositories + drop `loop` table (v8) | Create `TaskRepo`, `TeamRepo`, `MachineRepo`, `NoticeRepo`, `TimedRepo`, `EngineStateRepo`, `AuditLogRepo`. Route all DB reads/writes through repos. Add migration **v8**: `DROP TABLE loop`. | Delete `loop.value()`, `eng.col()`, `get()`, `put()`, `insert()`, `note()`, and ALL SQL from `eng.py`, `loop.py`, `shuffle.py`, `dash.py`. | **Enable hard `no-SQL-outside-store` check in `test_arch.py`.** Live v7 DB upgrades to v8. All tests green. |
| **4** | Core domain entities (`Task`, `Machine`, `Notice`, `Report`) | Create `domain/task.py`, `domain/machine.py`, `domain/notice.py`. Move all task state transitions, report handling, look creation/reopening, machine leasing, and notice tracking onto entities. Add pure in-memory domain tests. | Delete procedural task/machine helpers (`start`, `settle`, `new_state`, `set_lists`, `hold`, `no_machine`, `in_use`, `held`, `is_look`, `_nogo_urgent`, `notice`) from `eng.py`/`loop.py`. | No DB change. Domain tests run in < 0.1s with zero SQLite. All tests green. |
| **5** | `Member`, `TaskQueue`, `Team`, `ConfigValidator`, `ShufflePlan` | Create `domain/member.py`, `queue.py`, `team.py`, `config.py`, `shuffle_plan.py`. Move selection order, `first`/`takes_first`, `rest_minutes`, config validation, stats computation, and team shuffle planning into domain objects. | Delete `eng/shuffle.py` completely and procedural pick/config/stats helpers from `eng.py`. | **Enable hard `pure-domain` check in `test_arch.py`.** All tests green. |
| **6** | `Tmux`, `ProcessTable`, `InputLineGuard`, `PaneLocator`, `Agent`s | Create `agents/` (`tmux.py`, `process.py`, `guard.py`, `locator.py`, `transcript.py`, `base.py`, `claude.py`, `agy.py`, `fake.py`, `factory.py`). Shrink `eng/type_line.py` to a 20-line wrapper over `agents/`. | Delete `eng/window.py` completely and `look`, `asked`, `sessions`, `tops`, `signs`, `placed`, `claude`, `last_step`, `_run_cmd`, `invoke_send` from `loop.py`. | All tmux, `fake_member.py`, and `type_line.py` tests green. |
| **7** | `Snapshot`, `Action`, and 19 pure `Rule` classes | Create `rules/` (`snapshot.py`, `actions.py`, `ruleset.py`, and the focused rule modules). Add pure unit tests for every rule on in-memory `Snapshot` objects. | Delete `judge`, `of_reports`, `of_p1_busy`, `of_timed_machine`, `of_time`, `of_bottleneck`, `prepare_timed`, `of_out_member`, `of_member`, `of_jams`, `of_machine_holds`, `apply_checks`, `decide_notify`, `checkin`, and helpers from `loop.py`. | **Enable hard `no-side-effects-in-rules` check in `test_arch.py`.** All tests green. |
| **8** | `ActionExecutor`, `EventQueue`, `Engine`, `LeadWaiter` | Create `engine/` (`queue.py`, `executor.py`, `log_scanner.py`, `engine.py`, `waiter.py`). Move round orchestration, commit-before-Enter typing, concurrent sends, lead wake, and `eng wait` into `engine/`. | **Delete `eng/loop.py` and `eng/lead_wake.py` completely.** | **Enable hard `no-import-cycles` check in `test_arch.py`.** All tests green (including race and live-tmux tests). |
| **9** | Views (`DashboardView`, `Status*`, `StatsView`) + `cli/` Command classes | Create `views/` and `cli/` (one `Command` class per subcommand). Embed `DashboardView` rendering on `Engine`'s `DASH_TICK` event. Shrink `eng/eng.py` to a 15-line entrypoint. | **Delete `eng/dash.py` and `dash.beside()`.** Delete all old CLI/formatting code from `eng.py`. | **Enable hard function-length (<= 50L) and file-length (<= 350L) checks in `test_arch.py`.** All 27+ test suites green. |
| **10** | **Self-Healing (Part B)**: `Supervisor`, auto-restart, and idle recovery | Create `engine/supervisor.py`. Implement watchdog restarts (exit/crash/3-min stall + backoff + restart log/dashboard display), CLI `ensure_running()` in single window `eng-mgr` (skipped on `mode off`), engine fault isolation, and cleared-task / repeated-idle recovery in `MemberWorkRule`. | Delete any remaining bare `run` loop shortcut outside `Supervisor`/`Engine`. | New tests: stalled child restarted, crash backoff, dead supervisor respawned by `eng next`/`status` in one `eng-mgr` window, `mode off` stays off, fault isolation, cleared side/main task recovery. |
| **11** | **`Timed` base + `Monitor` & `Schedule`** | Create `domain/timed.py` (`Timed`, `Monitor`, `LogMonitor`, `CommandMonitor`, `Schedule`, `Trigger`, `WakePolicy`). Migration **v9** adds `schedule` table and extends `monitor`. Wire `TIMED_FIRE` in `Engine`'s `EventQueue`. Add `MonitorCmd` and `ScheduleCmd`; back `eng until`, `eng later`, and `checks` with `Monitor` and `Schedule`. | Delete special-case `until`/`check`/`later` plumbing replaced by `Timed`. | Live DB upgrades to v9. All `test_until`, `test_checks`, `test_timer_1037` tests green plus new `Monitor` and `Schedule` tests. |
| **12** | **Hosted `Job`s + `JobRunner` + `ShellGate` + Dashboard Jobs panel** | Add `Job(Timed)`, `Payload` (`Command`, `Script`, `ScriptFile`), `JobRun`, `ShellGate`, `engine/job_runner.py`, `engine/job_shim.py`, `cli/job_cmd.py`, and `JobsPanel` in `DashboardView`. Migration **v10** adds `job`, `job_run`, and `machine_use.holder_kind`. | None (purely additive on top of `Timed` and `EventQueue`). | Full test coverage: `Command`/`Script`/`ScriptFile` (missing & changed), all 5 triggers, downtime single-catchup, skip-if-running, process-group cancel/timeout, restart re-adoption, `ShellGate` refusal, machine lease wait, log cleanup, dashboard Jobs row. |

Note on existing tests during Steps 1 to 9:
- Tests that exercise CLI or domain behaviour through `eng.next_task`, `eng.report`, `eng.status`, `loop.one_round`, or `loop.value` are updated in the exact step that deletes those functions, pointing directly at the new `Command` / `Engine` / `Repository` / `Domain` APIs.
- No compatibility shim survives past the step that replaces it.

---

## 12. Automated Architectural Guardrails (`tests/test_arch.py`)

A dedicated stdlib-only `ast` test module runs with `python3 -m unittest discover tests` and fails the build if any rule regresses:

| Check | What It Inspects | Rule / Cap |
|---|---|---|
| `test_no_sql_outside_store` | All `.py` files under `eng/` outside `eng/store/`. | Fails on any `import sqlite3` or string literal containing SQL DML/DDL (`SELECT ... FROM`, `INSERT INTO`, `UPDATE ... SET`, `DELETE FROM`, `CREATE TABLE`, `ALTER TABLE`, `PRAGMA`). |
| `test_domain_is_pure` | All `.py` files under `eng/domain/`. | Fails on imports of `sqlite3`, `subprocess`, `os`, `sys`, `time`, `fcntl`, `termios`, `glob`, `pathlib`, or any sibling package (`store`, `agents`, `rules`, `engine`, `views`, `cli`). Fails on calls to `open()`, `time.time()`, `datetime.now()`. |
| `test_rules_have_no_io` | All `.py` files under `eng/rules/`. | Fails on imports of `sqlite3`, `subprocess`, `os`, `time`, `store`, `agents`, `engine`, `cli`, or calls to `open()`. |
| `test_no_import_cycles` | Import graph of every module in `eng/`. | Builds directed graph via `ast.Import` / `ast.ImportFrom` and runs DFS. Fails with the exact cycle path if any cycle exists. |
| `test_layer_direction` | Import graph of `eng/`. | Enforces the DAG in Section 2 (`domain` <- `rules`/`store`/`agents` <- `views` <- `engine` <- `cli`). |
| `test_function_length_cap` | Every `FunctionDef` / `AsyncFunctionDef` in `eng/`. | Hard cap: **50 lines** (excluding leading docstring). Fails with `file:line func_name (N lines > 50)`. |
| `test_file_length_cap` | Every `.py` file in `eng/`. | Hard cap: **350 lines**. Fails with `file (N lines > 350)`. |
| `test_stdlib_only` | All non-local imports in `eng/`. | Every top-level module name must be in `sys.stdlib_module_names`. |
| `test_only_fixed_line_types` | All calls to `Tmux.send_literal` or `InputLineGuard.type_safely`. | Verifies callers pass a `FixedLine` (or the one fixed lead-wake line), never arbitrary task or report text. |
| `test_emoji_two_cells` | `eng/views/dashboard.py` and `eng/views/cells.py`. | Preserves the `dash` invariant: every `So` symbol (excluding box-drawing `─│╭╮╰╯`) has `east_asian_width == "W"`, and `\ufe0f` never appears. |
