# Architecture of AEM

**Status:** design approved after two rounds of review. Built step by step, see section 11. Until a step is in `main`, `design.md` describes what runs.

## What was decided, and why
| Decision | Why |
|---|---|
| Real objects for member, task, machine and the rest. Each owns its data and its behaviour | The old code is functions on top of functions. Nobody can change it safely |
| One window, one `eng-mgr`. It holds the dashboard and every timer, watcher, schedule and loop | Loops spread over windows and agent sessions die unseen |
| AEM watches, repairs and wakes by itself. No watcher in an agent's session | A team once stood idle for over an hour because the lead's own watcher had ended |
| An agent hands over a command, a script text or a script file, to run now, at a time, after a delay, every N minutes or daily | Timers in an agent's session end with the session |
| Plugins add behaviour without touching AEM's code. Built-in parts use the same interface | Each team has its own needs. The first one is a status check of a team's test machines |
| SQLite stays, one file for each team, one more for shared machines | One computer, few writers, a backup is one file. The loose key table `loop` goes away |
| Every step deletes the code it replaces, keeps all tests green and can go live alone | No second version beside the old one, no big switch at the end |

## 1. Goals and Today's Problems

Today (branch `wake-lead-1161`), AEM spans 7 files and 5,983 lines with 254 functions/methods and only 4 small classes (`No`, `Planned`, `Screen`, `LeadWake`).

| File | Lines | Functions / Methods | SQL Sites | Problems |
|---|---:|---:|---:|---|
| `eng/loop.py` | 2,983 | 106 | 112 | Zero classes. `of_member` is 191 lines, `one_round` is 144, `decide_notify` is 115. Mixes probing, rules, SQL, typing, and check-ins. |
| `eng/eng.py` | 1,964 | 91 | 106 | Mixes CLI parsing, config validation, domain rules, SQL, and formatting. Imports `loop`, `shuffle`, `dash`, and `lead_wake`. |
| `eng/dash.py` | 416 | 25 | 8 | Duplicates DB opening and runs as a second polling process beside `aem run`. |
| `eng/window.py` | 218 | 13 | 0 | Stateless helpers reading raw config dicts. |
| `eng/lead_wake.py` | 204 | 9 | 5 | Mixes SQL, tmux typing, and retry logic in one class; imports `eng`, `window`, and `loop`. |
| `eng/shuffle.py` | 157 | 9 | 11 | Reaches into `eng` and `loop` internals and runs raw SQL. |
| `eng/type_line.py` | 41 | 1 | 0 | Reaches into `eng`, `loop`, and `window`. |

Key structural faults today:
1. Circular imports connect `eng.py` <-> `loop.py`, `eng.py` <-> `shuffle.py`, `eng.py` <-> `dash.py`, and `eng.py` <-> `lead_wake.py` <-> `loop.py`.
2. Raw SQL lives in five files (`eng.py`, `loop.py`, `shuffle.py`, `dash.py`, `lead_wake.py`).
3. Forty-three unrelated runtime keys live as JSON blobs in a single key-value table named `loop`.
4. Domain rules operate on untyped dicts and raw SQLite rows, so logic cannot be tested without SQLite and monkeypatched clocks.
5. Separate loops run in separate places (`aem run`, `aem dash` child, `aem wait`, and agent-owned timers).

Target architecture:
- Rich object-oriented domain with real entities, value types, and enums. Zero SQL, tmux, files, or clock inside the domain.
- One SQLite repository layer (`store/`) owning all SQL, transactions, and numbered migrations. Zero `loop` key-value table.
- One `Agent` interface (`agents/`) with `ClaudeAgent`, `AgyAgent`, and `FakeAgent`, plus `Tmux` behind its own class. For the lead, session status blocks only on `gone` or `waiting`, and the live screen decides when typing is safe.
- Pure `Rule` classes (`rules/`) taking a read-only `Snapshot` and returning typed `Action` objects. One `ActionExecutor` performs side effects.
- One `Registry` (`plugins/`) where built-in rules, checks, agents, triggers, dashboard panels, and commands register the exact same way as team plugins in `<team_dir>/plugins/`. External plugins run in time-limited child processes with JSON I/O and cannot reach `store`, `tmux`, or the database.
- One process (`Engine`) with one timed `EventQueue` for rounds, timers, monitors, schedules, hosted jobs, plugins, and dashboard updates.
- One small `Supervisor` in the single tmux window `eng-mgr` that watches the engine's heartbeat, restarts it on failure or stall, and is respawned by CLI commands if it dies.
- Python 3.9+ standard library only.

---

## 2. Package Layout and Dependency Rules

`eng/eng.py` and `eng/type_line.py` stay as thin CLI entrypoints (~20 lines each) so existing aliases and `team.json` paths keep working. All code lives in eight packages under `eng/`, plus a made-up example plugin under `examples/plugins/`.

```text
eng/
  eng.py                  Thin CLI entrypoint (calls cli.app.main)
  type_line.py            Thin answer_send entrypoint (calls agents.tmux + agents.agy)
  domain/                 Pure OOD model: entities, value types, enums, Timed, Team, TaskQueue
  store/                  SQLite Database, UnitOfWork, Migrator, and Repository classes (ALL SQL)
  agents/                 Agent ABC, ClaudeAgent, AgyAgent, FakeAgent, Tmux, ProcessRunner, ShellGate
  rules/                  Read-only Snapshot, Action types, Rule ABC, Check ABC, and built-in Rule classes
  views/                  Panel ABC, SnapshotBuilder, DashboardView, StatusTextView, StatusJsonView, StatsView, CheckinView
  plugins/                Registry, PluginRunner, plugin_worker, PluginProxy adapters, PluginManager, PluginAstGuard, sdk
  engine/                 EventQueue, Engine, DashboardThread, ActionExecutor, JobRunner, job_shim, Supervisor
  cli/                    CliApp, CliContext, Command ABC, and one Command class per subcommand
examples/
  plugins/lab_machines.py Made-up machine-status plugin + test (generic lab names only, never real hosts)
```

Strict acyclic dependency direction (checked automatically by `tests/test_arch.py`):

```text
                       +-------+
                       |  cli  |
                       +---+---+
                           |
           +---------------+---------------+
           v               v               v
      +--------+       +-------+       +-------+
      | engine |------>| views |       | store |
      +---+----+       +---+---+       +---+---+
          |                |               |
          v                |               |
     +---------+           |               |
     | plugins |-----------+               |
     +----+----+           |               |
          |                |               |
    +-----+-----+          |               |
    v           v          v               |
+--------+  +-------+      |               |
| agents |  | rules |<-----+               |
+---+----+  +---+---+                      |
    |           |                          |
    +-----------+--------------------------+
                v
          +----------+
          |  domain  |   (stdlib pure types only: dataclasses, enum, abc, typing)
          +----------+
```

Nothing imports upward. `domain/` imports nothing from `store/`, `agents/`, `rules/`, `views/`, `plugins/`, `engine/`, `cli/`, `sqlite3`, `subprocess`, `os`, `time`, `glob`, or `fcntl`. `plugins/` imports only `domain/`, `rules/`, `views/` (for `Panel`), and `agents/` (for `Agent` and `ProcessRunner`, never `agents.tmux`). Neither `plugins/` nor any team plugin file in `<team_dir>/plugins/` may import `store/`, `sqlite3`, `agents.tmux`, `engine/`, or `cli/`.

---

## 3. Domain Layer (`eng/domain/`)

The domain owns both data and behaviour. Every state is an `Enum`. Times, durations, leases, quotas, and context sizes are small immutable value types. No raw dicts or loose strings cross domain boundaries.

### 3.1 Text Class Diagram

```text
+-----------------------------------------------------------------------------+
|                              domain/values.py                               |
|  Enums: TaskState, ReportKind, NoticeMark, ActionKind, LoopMode,            |
|         AgentState, ScreenState, MachineReachability, JobState, WakeMode,   |
|         PluginKind, PluginStatus                                            |
|  Values: Timestamp, Duration, ClockTime, QuietWindow, ContextSize, Quota,   |
|          PaneId, MemberId, SessionPin, Lease, MachineHold, MachineStatus,   |
|          IdleOk, Handoff, Reservation, ScreenCheck, AgentSnapshot,          |
|          FixedLine, PluginRecord                                            |
+-----------------------------------------------------------------------------+

+------------------+       1     * +------------------+      1    1 +-----------------+
|       Team       |<>------------>|      Member      |------------>| AgentSnapshot   |
|------------------|               |------------------|             | state, context  |
| config           |               | id, name, group  |             | screen: Screen  |
| members          |               | levels, first    |             +-----------------+
| machines         |               | takes_first      |
| queue            |               | rest_minutes     |      0..1   +-----------------+
| reservations     |               | out_reason       |<>---------->| Handoff / IdleOk|
| jobs, monitors   |               | main/side task   |             +-----------------+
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
+----------------------+
|       Machine        |       +------------------+
|----------------------|       |      Notice      |
| name, group          |       |------------------|
| lease: Lease         |       | key, mark, text  |
| hold: MachineHold    |       | action, told_at  |
| status: MachineStatus|       | typed_at         |
|----------------------|       |------------------|
| is_available()       |       | is_read()        |
| lease_to()           |       | is_typed()       |
| release()            |       | mark_told(at)    |
| hold_for_lead()      |       | mark_typed(at)   |
| apply_status()       |       +------------------+
| dropped_mid_run()    |
+----------------------+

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
  v       v       v   |matches    |   |wake           |
Payload Trigger Wake  +-----------+   +---------------+
  ^       ^
  |       +-- RunNow, AtTime, AfterDelay, EveryInterval, DailyAt
  +-- Command, Script, ScriptFile

+-----------------------------------------------------------------------------+
|                     Unified Extension Registry (plugins/)                   |
|                                                                             |
|  +-------------+   built-ins and enabled plugin proxies use the same API    |
|  |  Registry   |--------------------------------------------------------+   |
|  +-------------+                                                        |   |
|    |       |       |        |          |          |                     v   |
|    v       v       v        v          v          v            +----------+ |
|  Rule    Check   Panel   Command*    Agent*    Trigger*        |PluginRun | |
|   ^        ^       ^        ^          ^          ^            |child proc| |
|   |        |       |        |          |          |            |JSON+kill | |
| Builtin  Builtin Builtin  Builtin    Builtin    Builtin        +----+-----+ |
|  &        &       &       (v1: slot  (v1: slot  (v1: slot           |       |
| Plugin   Plugin  Plugin   open)      open)      open)          +----+-----+ |
| Proxy    Proxy   Proxy                                         |<team>/   | |
|                                                                |plugins/*.| |
|  * Command, Agent, Trigger built-ins register here in v1;      |py        | |
|    external proxies plug in later (Command proxy in eng/cli/). +----------+ |
+-----------------------------------------------------------------------------+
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
| `ActionKind` | Enum: `NEXT`, `SAVE`, `CLEAR`, `RENAME`, `COMPACT`, `STOP`, `LATER_CMD`, `END_WAIT`, `RESTART`, `WAKE_LEAD`, `WAKE_JOB` | `is_typed_line() -> bool` | Only these actions can ever be delivered to a pane or `send`. |
| `LoopMode` | Enum: `LIVE`, `DRY`, `OFF` | | Closed set of 3 modes. |
| `AgentState` | Enum: `IDLE`, `BUSY`, `SHELL`, `WAITING`, `GONE`, `UNKNOWN`, `UNREADABLE` | `is_quiescent() -> bool`, `blocks_lead() -> bool` | `IDLE` and `SHELL` are quiescent. Only `GONE` and `WAITING` block the lead. |
| `ScreenState` | Enum: `READY`, `HAS_DRAFT`, `DIALOG`, `COPY_MODE`, `NO_PROMPT`, `UNREADABLE` | `can_type() -> bool` | Only `READY` allows typing into a pane. |
| `ScreenCheck` | `state: ScreenState`, `reason: str \| None` | `can_type() -> bool` | Non-empty `reason` whenever `state != READY`. |
| `MachineReachability` | Enum: `REACHABLE`, `ASLEEP`, `UNREACHABLE`, `UNKNOWN` | `is_usable() -> bool` | Only `REACHABLE` is usable for work. |
| `PluginKind` | Enum: `CHECK`, `RULE`, `PANEL`, `COMMAND`, `AGENT`, `TRIGGER` | `in_v1() -> bool` | Closed set of 6 extension kinds; first 3 (`CHECK`, `RULE`, `PANEL`) accept external plugins in v1. |
| `PluginStatus` | Enum: `DISABLED`, `ENABLED`, `CHANGED`, `FAULT_DISABLED` | `is_runnable() -> bool` | Only `ENABLED` runs. File edits flip status to `CHANGED` until re-enabled. |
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
| `Lease` | `machine`, `team_dir`, `project`, `holder_kind` (`"task"`\|`"job"`), `holder_id: int`, `until: Timestamp \| None`, `other_team_missing: bool` | `is_mine(team_dir)`, `is_expired(now)` | `holder_id > 0`. `MachineRepo` sets `other_team_missing` via `os.path.exists(team_dir)` so `domain/` never touches the filesystem. |
| `MachineHold` | `machine`, `by`, `why`, `since: Timestamp`, `until: Timestamp`, `expired_pending: bool` | `is_expired(now)` | `1 <= len(why) <= 300`, `until > since`. |
| `MachineStatus` | `machine`, `reachability: MachineReachability`, `in_use: bool`, `in_use_by: str \| None`, `product_version: str \| None`, `last_seen_at: Timestamp \| None`, `fresh_until: Timestamp`, `source_plugin: str` | `is_fresh(now)`, `unusable_reason(now) -> str \| None` | Replaces old `BusyStatus`. `in_use == True` requires non-empty `in_use_by`. |
| `PluginRecord` | `name`, `file_path`, `sha256`, `status: PluginStatus`, `author`, `kinds: tuple[PluginKind, ...]`, `consecutive_faults: int`, `last_fault_at`, `last_fault_msg`, `disabled_reason`, `last_run_ms` | `can_run(current_sha256) -> bool` | `consecutive_faults >= 0`. Never runs if disk hash differs from `sha256`. |
| `IdleOk` | `member_id`, `since: Timestamp`, `until: Timestamp`, `why`, `expired_pending: bool` | `is_expired(now)` | `until - since <= 45 min`, `1 <= len(why) <= 300`. |
| `Handoff` | `member_id`, `file_path`, `saved_at: Timestamp`, `session_id`, `deferred_task_id` | `is_fresh(now, max_age)` | Non-empty `file_path`. |
| `Reservation` | `task_id`, `member_id`, `not_before: Timestamp`, `created_at: Timestamp`, `warned_late: bool` | `is_due(now)` | `task_id > 0`. |
| `AgentSnapshot` | `state`, `since`, `context`, `quota`, `cache_ends`, `asked_at`, `wrote_at`, `session_id`, `session_name`, `model`, `short_turns`, `all_short`, `timer_end`, `screen: ScreenCheck \| None`, `why` | `idle_for(now)`, `cache_left(now, group_ttl)` | `context.tokens >= 0`, `short_turns >= 0`. |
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
- **Fields**: `name: str`, `group: str | None`, `lease: Lease | None`, `hold: MachineHold | None`, `status: MachineStatus | None`.
- **Methods**:
  - `is_available(now, for_holder=None) -> tuple[bool, str | None]` (checks lease, lead hold, and fresh `MachineStatus`: refuses if `reachability` is `ASLEEP`/`UNREACHABLE` or `in_use` is true by another actor, and returns the exact reason).
  - `lease_to(team_dir, project, holder_kind, holder_id, until, now) -> Lease`
  - `release(by, team_dir, is_lead, owner_id, force=False, other_team_exists=True) -> str | None` (uses `other_team_exists` / `lease.other_team_missing` so `aem free --force` works without `os.path.exists()` inside `domain/`)
  - `hold_for_lead(by, why, until, now)`
  - `release_hold()`
  - `apply_status(status: MachineStatus)`
  - `dropped_mid_run(prev_status: MachineStatus | None, now) -> str | None` (true with reason when a leased machine shifts from `REACHABLE` to `ASLEEP` or `UNREACHABLE`).
  - `is_overdue(now, holder_is_running) -> bool`
- **Invariants**:
  1. A machine cannot hold both a `Lease` and a `MachineHold` at the same time.
  2. Only the lease holder or a lead (or `--force` for another team's missing folder) may release a lease.
  3. A `MachineStatus` expires after `fresh_until` (default 5 minutes); when absent or stale for a machine with no status plugin, availability falls back to leases and holds alone.
- **Mutation authority**: `Team` (during task start/report/edit and job start/end), `ActionExecutor` (applying `Check` plugin machine status), and `TakeCmd` / `FreeCmd` / `HoldMachineCmd` via `MachineRepo`.

#### `Notice` (`domain/notice.py`)
- **Fields**: `id: int | None`, `key: str`, `at: Timestamp`, `mark: NoticeMark`, `member_id: str | None`, `task_id: int | None`, `text: str`, `helper: str`, `action: ActionKind | None`, `told_at: Timestamp | None`, `typed_at: Timestamp | None`.
- **Methods**: `is_read() -> bool`, `is_typed() -> bool`, `is_lead_notice() -> bool`, `mark_told(at)`, `mark_typed(at)`.
- **Invariants**:
  1. `key` is unique across the database.
  2. `mark == ACT` iff `action is not None`.
  3. Once `typed_at` is set, `mark_typed()` raises `InvalidTransition` (never typed twice).
  4. `mark_typed()` also marks `told_at` so live actions do not wake the lead.
- **Mutation authority**: `ActionExecutor` inserts notices and calls `mark_typed()`. `NoticesCmd` calls `mark_told()`. `ModeCmd` marks pending dry `ACT` notices told on mode switch.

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
  - `LogMonitor(Monitor)`: fields `file_path`, `matches`, `byte_pos`, `until`, `task_id`, `one_shot`, `ended_reason`, `matched_text`, `matched_line`. Methods: `apply_scan(new_pos, matched_text, matched_line, now)`. Replaces `aem until` and adds repeatable log monitors.
  - `CommandMonitor(Monitor)`: fields `name`, `argv`, `interval`, `timeout`, `until`, `wake`, `last_ok_at`, `err_seq`, `seq`. Methods: `apply_result(exit_code, output, now)`. Supports ad-hoc agent interval checks (team-level machine checks move to a `Check` plugin and `checks` in `team.json` is deleted in Step 12).
  - Mutation authority: `UntilCmd`, `MonitorCmd`, and `ActionExecutor`.
- **`Schedule(Timed)`**:
  - Fields: `trigger: Trigger`, `target_kind` (`"job" | "wake_member" | "wake_lead" | "deferred_task"`), `target_id: str | int`, `message: str`.
  - Methods: `due(now)`, `fire(now)` -> returns action to start target job, wake member/lead, or reopen deferred task.
  - Mutation authority: `ScheduleCmd`, `LaterCmd`, and `ActionExecutor`.

#### `ConfigValidator` (`domain/config.py`)
- **Fields**: `TeamConfig`, `Limits`, `KindSpec`, `SettingField` (frozen dataclasses). `TeamConfig.plugins` holds `dict[str, dict]` mapping plugin name to its raw settings object.
- **Methods**: `ConfigValidator.validate(raw: dict, plugin_schemas: dict[str, tuple[SettingField, ...]] | None = None) -> list[str]` (exact place-prefixed errors, including `plugins.<name>.<field>: ...`), `ConfigValidator.validate_open_work(old_team, new_cfg) -> list[str]`.
- **Invariants**: Rejects unknown keys (including legacy `checks` once Step 12 deletes it), invalid types, missing `kinds.look`, member/group/lead name collisions, `takes_first` outside `levels`, `answer_send` without `send`, `prepare_minutes` outside `2..5`, invalid plugin settings against their declared schema, or dropping anything used by open work or held machines.

---

## 4. Store Layer (`eng/store/`)

`eng/store/` is the ONLY package that imports `sqlite3` or holds SQL statements.

### 4.1 Database, Transactions, and Read-Only Snapshots (`store/db.py`)
- `TeamFolder`: resolves `--dir`, then `$ENG_DIR`, then main git checkout `.temp/eng-mgr` (via a tiny git helper in `store/db.py`). Holds paths for `team.json`, `team.before.json`, `eng.db`, `machines.db`, `loop.lock`, `supervisor.lock`, `heartbeat`, `supervisor.beat`, `db_fault.txt`, `loop.log`, `rounds.log`, `jobs/`, and `plugins/`.
- `Database`: opens `eng.db`, `ATTACH`es `machines.db` (or `machines_db`) as `use`, enables `PRAGMA foreign_keys = ON`, runs `Migrator.upgrade()`, and returns a `UnitOfWork` context manager or a short `BEGIN DEFERRED` read connection.
- `UnitOfWork`: begins `BEGIN IMMEDIATE` on entry (locking both `eng.db` and shared `machines.db`), exposes repository instances (`uow.tasks`, `uow.team`, `uow.machines`, `uow.notices`, `uow.timed`, `uow.plugins`, `uow.engine`, `uow.audit`), commits on clean exit, rolls back on exception. Supports explicit `uow.commit()` for the commit-before-Enter safety rule in `ActionExecutor`.
- `ReadOnlySnapshotDb`: opens `eng.db` and `machines.db` with `?mode=ro`, copies both into `:memory:` via `sqlite3.Connection.backup()`, and never writes a single byte to disk or blocks a running round. Used only for `aem plugin try NAME` and standalone CLI read-only snapshots (`aem dash`, `aem status`). Inside `Engine`, `SnapshotBuilder` checks `PRAGMA data_version` and `machines.db` `st_mtime_ns` and reads directly in `BEGIN DEFERRED` without copying the database.

### 4.2 Numbered Migrations (`store/migrations.py`)
`Migrator` reads `PRAGMA main.user_version` and runs each migration in order inside `BEGIN IMMEDIATE`:
- **v1 -> v6**: kept verbatim from today so old databases upgrade without loss.
- **v7 (Step 4, atomic store cutover)**: creates all new typed tables (`engine_state` including `lead_wake_blocked_since` and `lead_wake_blocked_reason`, temporary `lead_waiter`, `member_runtime` including `last_session_id` and `session_changed_at`, `member_idle_ok`, `member_handoff`, `task_deferral`, `task_reservation`, `machine_hold`, `p1_machine_wait`, `task_bottleneck`, `checkin_batch`, `checkin_state`, `checkin_waited`, `notice_seen`, `jam_log_dedup`, `monitor`, `monitor_busy_state`, `monitor_tell_dedup`), adds columns `task.quiet_window`, `task.escalate`, `report.escalate`, migrates all 43 existing JSON keys from `loop` into those tables, and executes **`DROP TABLE loop`** in the same transaction. No intermediate version ever writes to both `loop` and typed tables.
- **v8 (Step 10, delete `aem wait`)**: `DROP TABLE IF EXISTS lead_waiter` once `LeadWake` + `aem notices` is proven as the sole lead wake path.
- **v9 (Step 11, plugins)**: adds `plugin_state` table (`name`, `file_path`, `sha256`, `status`, `author`, `kinds_json`, `consecutive_faults`, `last_fault_at`, `last_fault_msg`, `disabled_reason`, `last_run_ms`, `last_run_at`) for enabled/disabled plugins, change detection, and fault accounting.
- **v10 (Step 12, machine status plugin)**: adds `machine_status` table (`machine`, `reachability`, `in_use`, `in_use_by`, `product_version`, `last_seen_at`, `fresh_until`, `source_plugin`) for the machine-status plugin, and drops legacy `monitor_busy_state` and `monitor_tell_dedup` when `checks` in `team.json` is deleted.
- **v11 (Step 13, `Timed`, `Monitor`, `Schedule`)**: adds `schedule` table and extends `monitor` for `LogMonitor` and ad-hoc `CommandMonitor`.
- **v12 (Step 14, hosted `Job`s)**: adds `job` and `job_run` tables in `eng.db`. Shared `machines.db` keeps its exact 5-column `use.machine_use` schema unchanged so other teams sharing `machines.db` never break. Job leases are stored in `CREATE TABLE IF NOT EXISTS use.job_machine_use (machine TEXT PRIMARY KEY, team TEXT, project TEXT, job INTEGER, until REAL)` inside `machines.db`, and `MachineRepo` uses explicit named columns for all inserts and checks both tables atomically under `BEGIN IMMEDIATE`.

### 4.3 Repository Classes

| Repository | Owned Tables / Files | Key Methods |
|---|---|---|
| `TaskRepo` | `task`, `task_after`, `task_looks_at`, `task_machine`, `task_who`, `worked_on`, `report`, `task_deferral` | `get(id)`, `load_queue()`, `save(task)`, `insert(task)`, `add_report(report)`, `delete_deferral(id)`, `done_since(ts)` |
| `TeamRepo` | `team.json`, `team.before.json`, `member_runtime`, `member_idle_ok`, `member_handoff`, `old_name`, `message` | `load_config()`, `write_config(cfg, backup=False)`, `load_members(cfg)`, `save_member(member)`, `pop_messages(member_id)`, `add_message(member_id, text)`, `record_old_name(name, member_id)` |
| `MachineRepo` | `use.machine_use` (5 columns unchanged), `use.job_machine_use`, `machine_hold`, `p1_machine_wait`, `machine_status` | `load_machines(cfg)`, `save_lease(lease)`, `delete_lease(machine)`, `release_for_holder(kind, id)`, `save_hold(hold)`, `delete_hold(machine)`, `save_statuses(statuses)`, `sync_p1_waits(active)` |
| `NoticeRepo` | `notice`, `checkin_batch`, `checkin_state`, `checkin_waited`, `notice_seen`, `task_bottleneck`, `jam_log_dedup` (plus temporary `lead_waiter` until Step 10 v8) | `insert_if_new(notice)`, `mark_typed(id, at)`, `mark_told(ids, at)`, `mark_told_and_reset_wake(ids, at)`, `unread_for_lead(mode)`, `recent_typed(limit)`, `last_typed_at(...)`, `load_batch()`, `save_batch()` |
| `TimedRepo` | `job`, `job_run`, `monitor`, `schedule`, `task_reservation` | `load_jobs()`, `save_job(job)`, `save_run(run)`, `running_runs()`, `load_monitors()`, `save_monitor(mon)`, `load_schedules()`, `save_schedule(sched)`, `load_reservations()`, `save_reservations(res)` |
| `PluginStateRepo` | `plugin_state` | `list_all()`, `get(name)`, `save(record)`, `set_enabled(name, sha256, author, kinds)`, `set_disabled(name, reason)`, `record_fault(name, msg, at, max_faults)`, `record_success(name, run_ms, at)` |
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
| `lead_woke` / `lead_wake` | `engine_state.lead_wake_tries`, `lead_wake_last_at`, `lead_wake_gone`, `lead_wake_pane`, `lead_wake_blocked_since`, `lead_wake_blocked_reason` | `EngineStateRepo` |
| `warned_free_ok` | `engine_state.warned_free_ok` | `EngineStateRepo` |
| `waiter` | `lead_waiter.waiter_id` (temporary in v7; dropped in Step 10 v8 when `aem wait` is deleted) | `NoticeRepo` -> `deleted` |
| `waiter_live` | `lead_waiter` (`waiter_id`, `pid`, `heartbeat_at`, `poll_every`) (temporary in v7; dropped in Step 10 v8) | `NoticeRepo` -> `deleted` |
| `states` | `member_runtime` (`state`, `since_at`, `used_tokens`, `quota`, `cache_ends_at`, `asked_at`, `wrote_at`, `session_id`, `last_session_id`, `session_changed_at`, `session_name`, `model`, `short_turns`, `all_short`, `timer_end_at`, `why`) | `TeamRepo` |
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
| `checks` | `monitor` (`kind='command'`) + `monitor_busy_state` + `monitor_tell_dedup` in v7; replaced by `machine_status` plugin and deleted in Step 12 (v10) | `TimedRepo` -> `MachineRepo` |
| `untils` | `monitor` (`kind='log'`, `task_id`, `file_path`, `matches_json`, `byte_pos`, `until_at`, `ended_reason`, `matched_text`, `matched_line`) | `TimedRepo` |

---

## 5. Agents and System Boundary (`eng/agents/`)

All tmux, process-table, Claude session file, and external-command I/O lives in `eng/agents/`. Built-in agents (`ClaudeAgent`, `AgyAgent`, `FakeAgent`) register in `Registry` through the exact same `Agent` base class that future plugins use.

### 5.1 Classes in `eng/agents/`

| Class | Fields | Methods | Invariants / Responsibility |
|---|---|---|---|
| `Tmux` | `server_spec: str` (socket path or `-L` name) | `run(*args)`, `server_id() -> tuple[str, str] \| None`, `list_panes()`, `capture_pane(pane, ansi=False)`, `cursor_and_mode(pane)`, `send_literal(pane, text)`, `send_enter(pane)`, `rename_window(win_id, title)`, `plan_moves(placed)`, `apply_moves(todo)`, `ensure_window(name, cmd)` | Strips `$TMUX` from env so it never talks to the wrong server. Only class that invokes `tmux`. `ensure_window` sets `remain-on-exit on` and uses `new-window` or `respawn-pane` when `#{pane_dead} == 1`, never `send-keys`. Never imported by `plugins/`. |
| `ProcessTable` | (stateless OS adapter) | `seats(panes) -> Callable[[int], tuple[str\|None, int]]`, `carriers(seat_fn) -> dict[str, set[str]]`, `pid_alive(pid) -> bool`, `proc_start(pid) -> str \| None`, `find_lockf_queues(patterns, min_age)` | Reads `ps` output safely with bounded timeouts. |
| `InputLineGuard` | `rule: str`, `prompt: str` | `strip_dim(row)`, `read_input_line(tmux, pane)`, `check_screen(tmux, pane) -> ScreenCheck`, `type_safely(tmux, pane, fixed_line, before_enter)`, `parse_timer_line(text, now)`, `screen_timer(tmux, pane, now)` | Enforces `isinstance(fixed_line, FixedLine)` at runtime and is the ONLY caller of `Tmux.send_literal`. Rejects dialogs, copy mode, non-dim drafts (owner or member text), missing prompts, and mismatched echoes. Invokes `before_enter()` right before Enter so DB commits happen first. |
| `PaneLocator` | `tmux: Tmux`, `procs: ProcessTable` | `scan_signs(cfg) -> Signs`, `locate(cfg, signs, had_env, pins) -> PaneMap` | Finds Claude panes by session name or `SessionPin`, external panes by `ENG_MEMBER`, fallback pane number only when uncontested. |
| `ProcessRunner` | `default_timeout: int` | `run_bounded(argv, stdin_text, timeout, cwd=None, env=None) -> ProcessResult` | Never uses `shell=True`. Uses `start_new_session=True` and kills the process group (`SIGTERM` then `SIGKILL`) on timeout. Shared by `AgyAgent`, `JobRunner`, and `PluginRunner`. |
| `ShellGate` | `gate_argv: tuple[str, ...] \| None` | `wrap(argv, cwd) -> list[str]` | Runs hosted job commands through the configured user shell gate (`meta.shell_gate`) as the same OS user. A job is never a way around a refused command. |
| `TranscriptReader` | `sessions_dir: str`, `projects_dir: str` | `list_sessions(seat_fn)`, `top_sessions(seat_fn)`, `read_last_step(jsonl_path, now)` | Reads tail 4 MiB of JSONL, skips `isSidechain`/`isMeta`/`<synthetic>`, handles `compact_boundary`, `queued_command`, and multi-tool turn durations. Handles panes hosting multiple sessions cleanly. |
| `Agent` (ABC) | `member_or_lead_id: str`, `pane: PaneId \| None` | `probe(now, include_screen=False) -> AgentSnapshot`, `check_screen() -> ScreenCheck`, `deliver(fixed_line, before_commit, allow_busy=False) -> DeliveryResult`, `restart(before_commit) -> DeliveryResult` | Uniform interface for every member and lead tool. Never accepts raw strings, only `FixedLine`. Registered in `Registry` by `agent_kind`. |
| `ClaudeAgent(Agent)` | `tmux`, `guard`, `transcripts`, `procs` | Implements `probe`, `check_screen`, `deliver` (with mid-round re-check + `InputLineGuard.type_safely`), `restart` (unsupported -> error) | Reads Claude session JSON + JSONL. Refuses panes owned by another member's session. When `allow_busy=True` (lead), session status blocks only on `GONE` or `WAITING`, and `check_screen()` / `InputLineGuard` decides whether typing is safe. |
| `AgyAgent(Agent)` | `state_cmd`, `send_cmd`, `answer_send_cmd`, `restart_cmd`, `tmux`, `guard`, `runner` | Implements `probe` (runs `state_cmd` + checks `screen_timer`), `check_screen` (delegates to `guard.check_screen` for `WAKE_JOB` / `WAKE_LEAD` / `answer_send`, or returns `READY` when `send_cmd` handles a fresh-session delivery), `deliver` (passes `FixedLine.text` on stdin to `send` or `answer_send`; for `WAKE_JOB` and `WAKE_LEAD`, requires `answer_send` AND `guard.check_screen().can_type()`, never `send`, and fails closed if absent or non-empty), `restart` (runs `restart_cmd`) | Covers agy and any external agent tool with CLI hooks. Runs `send` outside DB lock. Registered in `Registry` under `"external"`. |
| `FakeAgent(Agent)` | `snapshot: AgentSnapshot`, `screen: ScreenCheck`, `delivered: list[FixedLine]`, `fail_reason: str \| None` | Implements `probe`, `check_screen`, `deliver` (honoring `allow_busy` and `screen`), `restart`, plus test helpers `set_state(...)` and `set_screen(...)` | Pure in-memory test double. Lets tests simulate a `BUSY`-forever lead pane, open dialogs, half-typed owner text, and multi-session panes without tmux. |
| `AgentFactory` | `registry: Registry`, `tmux`, `procs`, `guard`, `transcripts`, `runner` | `build(member_or_lead, pane, cfg_entry) -> Agent` | Looks up the agent class from `Registry` (`"external"` if `state`/`send` is set, else `"claude"`, or a named kind). |

### 5.2 Lead Screen-Decides Contract (Job 1173)

A lead session with background tasks or sub-sessions stays `BUSY` (or shows `SHELL`) for hours even between turns, and a single pane may host several session records with stale `busy` timestamps. `Agent` models this directly instead of special-casing it in the loop:

1. **Members (`allow_busy=False`)** keep their strict rules: `deliver()` requires a quiescent session (`IDLE`, or `SHELL` when allowed) AND `ScreenState.READY`.
2. **The lead (`allow_busy=True`)** checks session status only for `AgentState.GONE` (pane or agent died) and `AgentState.WAITING` (open approval dialog). `BUSY` and `SHELL` do not block delivery because Claude Code queues a line typed while it works.
3. **The live screen decides:** `ClaudeAgent.check_screen()` and `InputLineGuard.type_safely()` inspect the pane right before typing. Typing proceeds only when `ScreenState == READY` (empty prompt, no dialog, not in copy mode, and no owner text in the input line).
4. **Owner draft safety and 10-minute visibility:** if the owner has text on the input line (`ScreenState.HAS_DRAFT`), `deliver()` never types and returns `DeliveryResult(ok=False, reason="owner text in input line")`. `LeadWakeRule` tries again next round without counting a try. If the lead cannot be typed to for **10 minutes** for any reason (owner draft, dialog, copy mode, no prompt, pane gone), `DashboardView`'s `LeadPanel` turns red and displays the reason.

---

## 6. Rules Layer (`eng/rules/`)

Every decision in the loop is a small class implementing `Rule`, and every periodic read-only external observation implements `Check`. Built-in rules and enabled team plugins register through the exact same `Registry` using these base classes:

```python
class Rule(ABC):
    name: str

    @abstractmethod
    def evaluate(self, snap: Snapshot) -> list[Action]:
        ...


class Check(ABC):
    name: str
    interval: Duration

    @abstractmethod
    def observe(self, snap: Snapshot, settings: dict) -> CheckOutput:
        ...
```

Rules are 100% pure. They take a frozen `Snapshot` and return typed `Action` objects. No rule imports `sqlite3`, `subprocess`, `Tmux`, `Agent`, `time`, or opens files. Even file metadata needed for direct-clear or handoff checks (`exists`, `size`, `mtime`) is gathered once before rules run and placed in `snap.file_stats`.

### 6.1 Read-Only Snapshot and Typed Actions

- **`Snapshot`** (`rules/snapshot.py`, `@dataclass(frozen=True)`):
  - `now: Timestamp`, `team: Team`, `engine_state: EngineState`, `agent_snapshots: dict[str, AgentSnapshot]`, `file_stats: dict[str, FileStat]`, `notices_by_key: dict[str, Notice]`, `recent_reports: tuple[Report, ...]`, `batch: tuple[BatchItem, ...]`, `seen_keys: frozenset[str]`, `checkin_state: CheckinState`, `active_queues: tuple[LockQueue, ...]`, `check_results: tuple[CheckRunResult, ...]`, `machine_statuses: dict[str, MachineStatus]`, `prev_machine_statuses: dict[str, MachineStatus]`, `plugin_records: tuple[PluginRecord, ...]`, `plugin_panels: tuple[RenderedPanel, ...]`, `load_avg: float`, `cpu_count: int`, `restarted_numbered_members: frozenset[str]`, `lead_pane_states: dict[str, AgentSnapshot]`, `lead_screen_checks: dict[str, ScreenCheck]`, `last_lead_edit_at: Timestamp | None`, `done_today: tuple[Task, ...]`, `recent_typed: tuple[Notice, ...]`, `supervisor_restarts: tuple[RestartEvent, ...]`.
- **`Action`** (`rules/actions.py`, frozen dataclasses):
  - `EmitNotice(notice: Notice)`
  - `DeliverAction(member_id, action: ActionKind, key, task_id, text, allow_shell, direct_clear_file=None)`
  - `WakeLeadAction(lead_name, pane, text, count)`
  - `RecordLeadWakeBlocked(since: Timestamp | None, reason: str | None)`
  - `EmitCheckin(notice: Notice, free_told_ids, expired_idle_ok_ids, snapshot_data, reason, count, oldest_age)`
  - `SkipCheckin(reason, wait_key=None)`
  - `UpdateReservations(reservations: dict[int, Reservation])`
  - `UpdateP1Busy(active: dict[tuple[int, str], Timestamp])`
  - `UpdateBottlenecks(active: dict[int, Timestamp])`
  - `UpdateWaitHistory(history: dict[str, tuple[int, ...]])`
  - `UpdateMachineStatus(statuses: tuple[MachineStatus, ...])`
  - `MarkOutClearDone(member_id)`
  - `ClearExpiredMachineHolds()`
  - `DropBusyBatch(pairs: frozenset[tuple[str, str]])`
  - `LogDiagnostic(dedup_kind, target, dedup_key, message)`

### 6.2 Built-In Rule Classes

Each built-in rule owns one clear slice of the old `loop.py`, stays under 50 lines per method, and registers into `Registry.register_rule()`.

| Rule Class | Module | Decision Owned |
|---|---|---|
| `ReportRule` | `rules/reports.py` | Turns unseen reports into `NOW` or `LATER` notices. Deduplicates identical reports within 5 min. Classifies `WAIT` and escalates urgent `NOGO`. |
| `OvertimeRule` | `rules/time_rules.py` | Notices for tasks past `due` and machines held past `until` (or held by non-running tasks). Marks `NOW` if another task waits for the machine. |
| `MachineHoldRule` | `rules/machines.py` | Emits one `LATER` notice when a lead machine hold expires, then clears the pending flag. |
| `MachineDropRule` | `rules/machines.py` | Detects when a leased machine shifts from `REACHABLE` to `ASLEEP`/`UNREACHABLE` mid-run (`Machine.dropped_mid_run`) and wakes the lease holder (member or lead) with a notice. |
| `P1BusyMachineRule` | `rules/machines.py` | Tracks P1 READY tasks stuck on unavailable/in-use machines and escalates to `NOW` after 10 min. |
| `TimedMachineBlockRule` | `rules/machines.py` | Warns `NOW` starting 5 min before a timed READY task's `not_before` if a machine blocks it, naming the machine and reason/holder. |
| `BottleneckRule` | `rules/queue_rules.py` | Notices when a P1/P2 READY task has only busy eligible members for >= 15 min, with concrete unblock hints. |
| `TimedReservationRule` | `rules/timed_prep.py` | Reserves a fitting member 2 to 5 min before a timed READY task, sends `STOP` to a busy lower-priority member once, warns `NOW` at <= 1 min. |
| `MemberHealthRule` | `rules/member_health.py` | Alerts `NOW` on `waiting`/`gone`/`unreadable` >= 2 min, busy stuck >= 25 min (excluding sleep gaps), and `LATER` on quota < 5%. |
| `MemberTimerRule` | `rules/member_health.py` | Prompts `LATER_CMD` when a member sleeps on its own screen timer > 5 min away on a running task. |
| `MemberContextRule` | `rules/member_ctx.py` | Manages `/compact` near cache end, save-first vs direct `/clear`, `--continues` / waiting-for-look context retention, per-group `idle_context` and `cache_minutes`, bad handoff notices, and external clear guards (`RESTART` / `END_WAIT` / `NOW`). |
| `OutMemberClearRule` | `rules/member_ctx.py` | Clears context once for a member marked `out` unless `--keep-context` was set. |
| `MemberRenameRule` | `rules/member_work.py` | Emits `RENAME` after `aem team apply` until the session's own name matches. |
| `MemberUntilRule` | `rules/member_work.py` | Emits timeout `NOW` notice and `NEXT` wake-up when a `LogMonitor` (`aem until`) ends. |
| `MemberWorkRule` | `rules/member_work.py` | Handles 2-min idle reminder (with bounded repeat on continued idleness), 5-min idle `NOW` alert, post-clear recovery for running main and side tasks, `answer_send` wake-up, leftover-shell handling, and idle next-task handout. |
| `JamRule` | `rules/jams.py` | Detects `lockf` queues under low CPU load, mostly-waiting members (16/20 rounds) + side-task offer, and short-turn spinning with >= 100k context. |
| `CheckNoticeRule` | `rules/checks.py` | Legacy bridge for `team.json` `checks` during Steps 6 to 11. Deleted in Step 12 when the machine-status plugin replaces `checks`. |
| `CheckinRule` | `rules/checkin.py` | Batches `LATER` notices, evaluates 30-min summary / half-team-free / decision-free / P1-wait triggers, applies `LEAD_QUIET` and `SOON` wait-once, and formats the <= 15-line consolidated notice via `CheckinView`. |
| `LeadWakeRule` | `rules/lead_wake.py` | Emits `WakeLeadAction` (`Run: ... eng.py notices`) when unread notices exist, mode is `live`, lead status is neither `GONE` nor `WAITING`, `lead_screen_checks[lead].can_type()` is true, and retry schedule is due (immediate try 1, 5 min after try 1, 10 min after try 2+). Records `RecordLeadWakeBlocked` when blocked (owner draft, dialog, copy mode, pane gone) and raises a red dashboard alarm after 10 minutes blocked or 3 unread tries. |
| `TmuxRestartRule` | `rules/member_health.py` | Emits `NOW` notice when tmux server PID/start changed for members relying on fallback pane numbers. |

Note: `Timed` items (`Job`, `Monitor`, `Schedule`) are dispatched directly by `Engine`'s `EventQueue` on `TIMED_FIRE`, not by a duplicate rule on every 60s round.

`RuleSet` reads all rules from `Registry.rules()` (built-in rules in deterministic order, followed by enabled rule plugins sorted by name) and hands the resulting `list[Action]` to `ActionExecutor`. Each plugin rule runs inside a fault boundary so one failing plugin never stops built-in rules or other plugins.

---

## 7. Engine, Self-Healing, Hosted Jobs, and Plugins (`eng/engine/`, `eng/plugins/`)

One process runs everything for one team, inside the single tmux window `eng-mgr`. No second loop, no separate dashboard subprocess, and no agent-side watcher exists.

### 7.1 Single Timed Event Queue (`engine/queue.py`, `engine/engine.py`)

`EventQueue` wraps Python's `heapq` around `ScheduledEvent(due_at: float, seq: int, kind: EventKind, ref_id: int | None)`.

`Engine` holds `loop.lock` (`fcntl.flock` + `os.path.samestat` verification), registers all built-in extensions into `Registry`, and runs ONE main loop:

```text
Supervisor (foreground in tmux window "eng-mgr", holds supervisor.lock, writes supervisor.beat)
  |
  +-- spawns child: Engine (holds loop.lock, owns Registry, writes heartbeat)
        |
        +-- EventQueue (heapq, single engine loop)
        |     |-- ROUND_TICK   (every 60s: sync enabled plugins, probe agents + lead screen,
        |     |                 scan logs, run due Check plugins, evaluate RuleSet [built-ins +
        |     |                 Rule plugins], execute Actions, render Panel plugins, update beat)
        |     |-- TIMED_FIRE   (single dispatcher at exact due_at of any Job, Monitor, or Schedule;
        |     |                 reloaded from TimedRepo whenever PRAGMA data_version changes)
        |     |-- JOB_REAP     (every 5s while any JobRun is active: read exit files, check timeouts & PIDs, trigger wakes)
        |     +-- LOG_CLEANUP  (daily: prune old job run logs)
        |
        +-- DashboardThread (daemon thread inside the same Engine process when stdout is a TTY)
              +-- wakes every 1s, reads atomically swapped immutable Snapshot reference,
                  writes DashboardView to TTY via non-blocking I/O (50 ms select; drops frame
                  on backpressure so tmux copy-mode or scrollback can never stall EventQueue)
```

How `Engine` stays fast and non-blocking:
1. Slow I/O (probing agents, scanning logs, running due `Check` plugins, running `Rule`/`Panel` plugin child processes, executing external `send` commands) runs outside the SQLite write lock. Parallel external `send` commands and `Check` plugins use short-lived worker threads joined before the round closes.
2. Hosted `Job` processes run detached in their own session (`start_new_session=True`), never blocking the event queue.
3. **No 2-second DB copies inside `Engine`:** `Engine` checks `PRAGMA data_version` on `eng.db` and `st_mtime_ns` on `machines.db` (every 2s between rounds and after each round). Only when a CLI command changed the DB does `Engine` rebuild `Snapshot` using a short `BEGIN DEFERRED` read transaction, then atomically swaps the immutable `Snapshot` reference for `DashboardThread` and reloads `EventQueue` from `TimedRepo` if any `Timed` item changed.
4. **Non-blocking `DashboardThread`:** `DashboardThread` runs inside the single `Engine` process and renders `DashboardView` from the swapped `Snapshot` reference every 1s. Before writing to the TTY, it checks write readiness with `select.select([], [fd], [], 0.05)` (or `O_NONBLOCK`) and drops the frame on backpressure. If the owner enters tmux copy-mode (`Ctrl-b [`) or scrolls `eng-mgr`, `EventQueue` keeps running and never stalls or triggers a false 3-minute kill. Any render error is caught, logged once, and shown in the top banner.
5. `Engine` wakes immediately between 60s rounds whenever a `TIMED_FIRE`, `JOB_REAP`, or `LOG_CLEANUP` event is due, and exits cleanly only on `SIGINT`/`SIGTERM`.

### 7.2 ActionExecutor (`engine/executor.py`)

`ActionExecutor` is the ONLY place where rule decisions (built-in or plugin) produce side effects:
1. Validates every `Action` returned by a v1 plugin `Rule` or `Check` against a strict declarative allowlist: only `EmitNotice`, `UpdateMachineStatus`, and `LogDiagnostic` are allowed, under the same `dry`/`off` mode and notice limits as built-in rules. `DeliverAction`, `WakeLeadAction`, and any other action type from a plugin are rejected and counted as a plugin fault, so no v1 plugin can trigger typing into a pane.
2. Persists `EmitNotice`, `EmitCheckin`, `SkipCheckin`, `UpdateReservations`, `UpdateP1Busy`, `UpdateBottlenecks`, `UpdateWaitHistory`, `UpdateMachineStatus`, `RecordLeadWakeBlocked`, `MarkOutClearDone`, `ClearExpiredMachineHolds`, `DropBusyBatch`, and `LogDiagnostic` in a single `UnitOfWork`.
3. Executes `DeliverAction`:
   - Re-checks `mode == live`, pane stability, `out` flag, `never_type`, task state, and the updated once-per-task typing fence under the `UnitOfWork` write lock right before acting.
   - **Updated typing fence (fixes repeated idle reminders and external `/clear` recovery):**
     - `remind` notices carry a bounded retry bucket (`remind <task_id> <bucket>`, every 10 min up to `limits.idle_remind_max`, default 3 per idle episode). The once-per-task fence exempts `remind` notices with a new retry bucket up to the cap, while still preventing duplicate typing of the same bucket.
     - Whenever `AgentSnapshot.session_id` changes from `member_runtime.last_session_id`, `Engine` records `member_runtime.session_changed_at = now`. The typing fence resets at `max(last_clear_typed_at, session_changed_at, last_answered_at, last_returned_at, last_until_ended_at)`, so an external `/clear` (with no `CLEAR` notice) still lets `MemberWorkRule` recover the member's running main and side tasks.
   - For `ClaudeAgent`: calls `agent.deliver(fixed_line, before_commit=record_and_commit, allow_busy=False)` while holding the DB lock so `notice.typed`, handoff consumption, and `message` rows commit BEFORE Enter is pressed.
   - For `AgyAgent`: prepares the send under the lock, runs `send`/`answer_send`/`restart` outside the lock in parallel worker threads, and records the result in a follow-up `UnitOfWork`. For `ActionKind.WAKE_JOB`, `AgyAgent` uses **only** `answer_send` + `InputLineGuard` (never `send`, which starts a new session and can wipe context); if `answer_send` is absent or the screen is not `READY`, it fails closed, keeps the wake message queued, and emits a `NOW` lead notice.
4. Executes `WakeLeadAction`:
   - Builds `FixedLine` for `ActionKind.WAKE_LEAD` (`Run: <eng.py notices>`). Never types `aem wait` or free text.
   - Under the `UnitOfWork` write lock right before typing, re-checks `mode == live`, unread notice count > 0, retry schedule due, `tmux` server ID matches `engine_state.tmux_pid`/`tmux_start`, path safety regex, lead pane is not a member's session, lead `state` is not `GONE` or `WAITING`, and `session_id` has not changed since probe.
   - Calls `lead_agent.deliver(fixed_line, before_commit=record_and_commit, allow_busy=True)`. For `ClaudeAgent`, `deliver()` always goes through `InputLineGuard.type_safely()` (empty input line, no dialog, no copy mode, echo match before Enter). For a lead configured as an external tool (`AgyAgent`), `deliver()` uses `answer_send` + `InputLineGuard` (never `send`), and if the lead pane is neither Claude Code nor a configured `answer_send` tool or no empty prompt is positively identified, it fails closed without typing.
   - If blocked (for example, owner text in the input line, open dialog, copy mode, or no prompt), records `lead_wake_blocked_since` and `lead_wake_blocked_reason` without incrementing tries.
5. Dispatches due `Timed` events directly from `Engine`'s `EventQueue` (`TIMED_FIRE`) to `JobRunner`, `LogScanner`, or `Schedule` wake delivery (using `ActionKind.WAKE_JOB` for member wakes).

### 7.3 Self-Healing Architecture (Self-Healing Part B)

The current detached `aem run` supervisor is documented in [Engine recovery](../README.md#engine-recovery). The broader design below includes future recovery of the supervisor process itself.

1. **Supervisor watchdog (`engine/supervisor.py`)**:
   - `aem run` starts `Supervisor` in the foreground of tmux window `eng-mgr`.
   - `Supervisor` acquires `supervisor.lock`, starts `Engine` as a child process sharing the terminal TTY, polls every 15 seconds, and atomically writes `supervisor.beat` (`{"pid", "proc_start", "wall", "mono", "seq"}`) on every 15s tick.
   - `Engine` atomically writes `heartbeat` (`{"pid", "proc_start", "wall", "mono", "seq", "mode"}`) on every round and **keeps touching `heartbeat` every 60s while `mode == off`** so switching `off -> live` never causes an immediate stall kill.
   - **Sleep-safe 3-minute stall detection:** `Supervisor` tracks `last_progress_mono = time.monotonic()` whenever `heartbeat["seq"]` advances, and resets `last_progress_mono = now_mono` whenever it detects a system sleep or clock jump (`abs(dt_wall - dt_mono) > 30s` between 15s ticks). It restarts `Engine` only when the child exits/crashes (except intentional `SIGINT`/`SIGTERM`) or `now_mono - last_progress_mono > 180s` while `mode != off`. Mac sleep never triggers a false stall kill.
   - On stall: sends `SIGTERM`, waits 5s, sends `SIGKILL`, resets terminal escape modes (`\x1b[?7h\x1b[?25h\x1b[?1049l`).
   - **Backoff**: if the child runs for less than 60s before failing, wait doubles: `2s -> 4s -> 8s -> 16s -> 32s -> 60s` cap. Running healthy for >= 5 min resets backoff to `2s`.
   - **Visibility**: every restart appends a timestamped line to `loop.log` and records `(at, reason, count)` in `engine_state`, which `DashboardView` displays in the header and lead panel.
2. **Dead- or hung-supervisor self-repair (`Supervisor.ensure_running`)**:
   - Every normal CLI command (`next`, `report`, `status`, `add`, `edit`, `answer`, `notices`, `job`, etc.) runs a fast non-blocking check (< 10 ms):
     - Skips if `mode == off`, if `ENG_NO_AUTOSTART=1` (used in unit tests), or if `team.json` does not exist yet.
     - Probes `supervisor.lock` with a non-blocking `flock`:
       - If **held**, reads `supervisor.beat`. Because `time.monotonic()` on macOS pauses during Mac sleep, a healthy supervisor waking from sleep has `now_mono - beat["mono"] <= 15s` and CLI does nothing. Only if `now_mono - beat["mono"] > 180s` AND `now_wall - beat["wall"] > 180s` (hung supervisor holding `supervisor.lock`), CLI verifies `beat["pid"]` is alive with matching `ProcessTable.proc_start(pid) == beat["proc_start"]`, sends `SIGTERM` (then `SIGKILL` after 5s if still matching), and respawns.
       - If **not held**, respawns immediately.
     - **Safe `Tmux.ensure_window("eng-mgr", cmd)` (never `send-keys`):** configures window `eng-mgr` with `remain-on-exit on`. If no `eng-mgr` window exists, creates it once with `tmux new-window -d -n eng-mgr <cmd>`. If `eng-mgr` exists and `#{pane_dead} == 1`, restarts it with `tmux respawn-pane -t <pane> <cmd>`. Never runs `send-keys` into any shell, so it can never type over owner text. If a live non-AEM shell occupies `eng-mgr` without holding `supervisor.lock`, logs a clear warning instead of typing into it.
     - No `launchd`, no login items, no cron outside AEM.
3. **Fault isolation and DB-failure wake-up inside `Engine`**:
   - Each round wraps probing, DB transactions, rule evaluation, and action execution in fault boundaries.
   - A locked or damaged DB, missing folder, missing tmux pane, or failing plugin never exits `Engine`. The fault is logged to `loop.log` and recorded as a `NOW` notice.
   - **Direct lead alert when SQLite cannot be written:** if SQLite fails to open or write for **2 consecutive rounds**, `Engine` writes the fault details atomically to `<team_dir>/db_fault.txt` (and `loop.log`), shows it in the dashboard banner, and triggers a direct in-memory rate-limited `LeadWake` (immediate, then every 15 min) using `lead_agent.deliver(FixedLine(ActionKind.WAKE_LEAD, ...), before_commit=noop, allow_busy=True)` through `InputLineGuard`, requiring zero DB writes. `NoticesCmd` reads and displays `db_fault.txt` even if SQLite is broken. When SQLite recovers, `Engine` deletes `db_fault.txt`.
4. **Crash-safe recovery from stored state**:
   - On `Engine` startup, `Engine.recover()` loads all open tasks, `LogMonitor` byte offsets, `Task` start times, `Reservation`s, `Notice.typed_at` marks, and active `JobRun` rows.
   - Nothing is typed twice because `notice.typed` committed before Enter.
   - Running hosted jobs survive `Engine` restart and are re-adopted by `JobRunner.reconcile()`.
5. **Cleared-context and stuck-idle member recovery**:
   - When a member's context was cleared while it still owns a running main task OR a running side task (whether cleared by AEM or externally via `/clear`, detected by `session_changed_at` or unread clear message), `MemberWorkRule` emits `NEXT` and the updated typing fence (Section 7.2 #3) permits delivery so the member immediately gets its task back.
   - When a member stays idle with a running task (and no open `QUESTION`, no `hold`, no active `LogMonitor`), `MemberWorkRule` reminds at 2 min, alerts the lead `NOW` at 5 min, and repeats `NEXT` reminders every 10 min using bounded retry buckets (`remind <task_id> <bucket>`, up to `limits.idle_remind_max`, default 3) while respecting `never_type`.

### 7.4 Hosted Jobs, Monitors, and Schedules (`engine/job_runner.py`, `engine/job_shim.py`)

#### What to run (`Payload`)
- `Command(argv)`: one-line command (`aem job run -- cargo test -j 4`).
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
- **Timeout and cancel**: `job_shim.py` enforces `job.timeout` (default 30 min, configurable via `--timeout` and `limits.job_timeout_minutes`). On timeout or `aem job cancel ID`, `os.killpg(pgid, SIGTERM)` followed after 2s by `SIGKILL` ends the job and every child it started, and nothing else.
- **Exit handoff & restart re-adoption**: `job_shim.py` writes stdout+stderr to `<team_dir>/jobs/<job_id>/<run_id>.log` and atomically writes `<run_id>.exit.json` (`rc`, `ended_at`, `timed_out`, `refused_by_gate`) in a `finally` block. On restart, `JobRunner.reconcile()` checks each `RUNNING` `job_run`: reads `.exit.json` if present, verifies `pid_alive(pid)` + `proc_start` match if still running, or marks crashed if gone.
- **Machine lease**: a job with `--machine M` acquires a `Lease(holder_kind="job", holder_id=job.id, until=now + timeout)` stored in `use.job_machine_use` (leaving `use.machine_use`'s 5 columns untouched for older teams) through `MachineRepo` before launching and releases it on finish/cancel. If `M` is in use, held, or unavailable, the job enters `JobState.WAITING_MACHINE` and retries on each round or machine release.
- **Wake delivery (`WakePolicy`)**: `ALWAYS`, `ON_FAIL`, `ON_MATCH(pattern)`, `NEVER`. Wake text carries `job_id`, `exit_code`, and `log_path`. If owner is a member, `ActionExecutor` queues the wake message in `TeamRepo` (with exit code and log path) and delivers `FixedLine(ActionKind.WAKE_JOB, ...)` (`Run: ... eng.py job show <id>`): through `InputLineGuard.type_safely` for `ClaudeAgent`, or through `answer_send` + `InputLineGuard` (never `send`) for `AgyAgent`. If `answer_send` is absent or the input line is non-empty, delivery fails closed, keeps the wake message queued, and emits a `NOW` lead notice. If owner is the lead or has left the team, delivered as a lead notice. The same `ActionKind.WAKE_JOB` path handles `Monitor` and `Schedule` member wakes.
- **Log retention**: `JobRunner.cleanup_logs()` keeps the newest `limits.job_logs_keep` (default 20) run logs per job and removes logs of terminal jobs older than 7 days.

### 7.5 Plugin Runtime, Isolation, Lifecycle, and First Plugin (`eng/plugins/`)

An agent adds team-specific behaviour without touching AEM's code by putting one file in `<team_dir>/plugins/<name>.py` (with its unit test beside it in `<team_dir>/plugins/test_<name>.py`).

#### One Registry, No Second Mechanism (`plugins/registry.py`)
Every extension kind uses one base class and one `Registry` for both built-in components and team plugins:

| Extension Kind | Base Class | Registered Built-Ins | External Plugins in v1? |
|---|---|---|---|
| `check` | `rules.Check` | None once `checks` in `team.json` is deleted | **Yes (v1):** periodic read-only observation returning machine status and notices |
| `rule` | `rules.Rule` | All built-in rules (`ReportRule`, `OvertimeRule`, `MachineDropRule`, ...) | **Yes (v1):** read-only `Snapshot` in, validated `Action` list out |
| `panel` | `views.Panel` | `LeadPanel`, `MembersPanel`, `TasksPanel`, `MachinesPanel`, `JobsPanel`, `TypedPanel` | **Yes (v1):** read-only `Snapshot` + size in, rendered lines out |
| `command` | `cli.Command` | All built-in CLI subcommands (`NextCmd`, `ReportCmd`, ..., `PluginCmd`) | **Later (slot open):** built-in commands register in `Registry` via `cli/`. If external `command` plugins are added later, their proxy lives in `eng/cli/` (never `eng/plugins/`, keeping the layer DAG acyclic) and returns text/JSON only |
| `agent` | `agents.Agent` | `ClaudeAgent`, `AgyAgent`, `FakeAgent` | **Later (slot open):** `AgyAgent` hooks already cover external tools; adding a `PluginAgentProxy` plugs into the existing `Registry` slot later |
| `trigger` | `domain.Trigger` | `RunNow`, `AtTime`, `AfterDelay`, `EveryInterval`, `DailyAt` | **Later (slot open):** built-in 5 triggers cover current jobs; custom triggers plug into `Registry` later |

Built-in parts register directly as Python instances or factories. Enabled v1 team plugins are wrapped by thin proxy classes (`PluginCheckProxy`, `PluginRuleProxy`, `PluginPanelProxy`) in `eng/plugins/proxies.py` implementing the exact same ABCs and registered in the same `Registry`.

#### Real Time Limits and Sandbox Isolation (`plugins/runner.py`, `plugins/worker.py`, `plugins/ast_guard.py`)
Python threads cannot be killed when code hangs in a syscall, subprocess, or tight loop, and in-process imports could reach SQLite or tmux. Every external plugin call therefore runs out-of-process:
1. **Static AST gate (`PluginAstGuard`)**: runs on `aem plugin try`, `aem plugin enable`, and before every load. Rejects any plugin file that imports `sqlite3`, `eng.store`, `eng.agents.tmux`, `eng.engine`, or `eng.cli`, invokes `tmux`, or opens `.db` files directly.
2. **Child process with JSON I/O**: `PluginRunner` spawns `python3 -m eng.plugins.worker` via `ProcessRunner.run_bounded(...)` with `start_new_session=True`, a neutral temporary `cwd`, and an explicit allowlisted `env` containing only `PATH`, `HOME`, and `PYTHONPATH` (restricted to `<team_dir>/plugins` plus `eng/plugins/sdk.py`, which exposes only pure value/data contracts; never inheriting `TMUX`, `ENG_DIR`, or any DB path). Input is a serialized read-only `Snapshot` slice plus the plugin's validated settings JSON on stdin; output is declarative JSON on stdout. `PluginAstGuard` plus this clean `env` and `cwd` is a guardrail for team-authored, lead-pinned plugins, not an OS security sandbox.
3. **Hard wall-clock cutoff**: per-kind default timeouts (`panel`: 1s, `rule`: 2s, `check`: 10s; configurable up to a hard cap in `team.json`). If the plugin hangs or exceeds its limit, `ProcessRunner` sends `SIGTERM` to the child's process group (`os.killpg`) and `SIGKILL` after 2s, ending the plugin and everything it spawned without stalling the round.
4. **Fault accounting and auto-disable**: any exception, timeout, malformed JSON, or disallowed action is caught, logged to `loop.log`, increments `plugin_state.consecutive_faults`, and emits a `NOW` notice to the plugin's declared author (if an active member) and the lead. After `limits.plugin_max_faults` (default 3) consecutive faults, `Engine` sets `status = FAULT_DISABLED` with `disabled_reason` and stops calling it. The round always continues.
5. **Declarative actions only (no pane typing)**: plugins never touch SQLite, `UnitOfWork`, `Tmux`, or `Agent`. In v1, `ActionExecutor` accepts only declarative `EmitNotice`, `UpdateMachineStatus`, and `LogDiagnostic` from plugin `Rule`s and `Check`s (under the same `dry`/`off` mode and notice limits as built-in rules). `DeliverAction` and `WakeLeadAction` from plugins are rejected, so no plugin can trigger typing into a pane.

#### Settings Validation and Plugin Lifecycle (`plugins/manager.py`, `cli/plugin_cmd.py`)
- **Settings**: live in `team.json` under `"plugins": { "<name>": { ... } }`. Each plugin declares a pure data `SETTINGS_SCHEMA` (field names, types, required flags, defaults, min/max bounds). `ConfigValidator` checks `team.json["plugins"][name]` against that schema during `aem config`, `aem plugin try NAME`, and `aem plugin enable NAME`, reporting exact place-prefixed errors (`plugins.<name>.<field>: ...`).
- **Never auto-loaded**: dropping or editing a file in `<team_dir>/plugins/` never activates it.
- **`aem plugin try NAME`**: validates AST rules and settings, opens a `ReadOnlySnapshotDb` copy (zero writes to `eng.db`, zero tmux typing), runs the plugin in its child worker against that copy, validates all returned outputs, and prints what it would emit plus elapsed milliseconds.
- **`aem plugin enable NAME`** (lead-only): runs `try` if not clean, records the file's SHA-256 hash and `status = ENABLED` in `plugin_state`, and resets fault counters. **No restart needed**: `Engine` reconciles `plugin_state` at the start of every round and hot-loads enabled plugins immediately.
- **Change detection**: if an enabled plugin file changes on disk (SHA-256 mismatch), `Engine` refuses to execute it, flips `status = CHANGED`, raises a `NOW` notice to the lead, and waits for a fresh `aem plugin try NAME` and `aem plugin enable NAME`.
- **`aem plugin disable NAME`** (lead-only): sets `status = DISABLED`, unregisters the plugin on the next round, and clears stale plugin-owned panel or machine-status state.
- **`aem plugin list`**: prints all discovered plugins, kinds, status (`enabled`, `disabled`, `changed`, `fault-disabled`), author, last run time, and fault count.
- **`aem plugin new KIND NAME`**: generates a small working example plugin in `<team_dir>/plugins/<name>.py` and a runnable `unittest` file `<team_dir>/plugins/test_<name>.py`.

#### First Real Plugin: Team Machine Status (and Deleting `checks` in `team.json`)
The first real plugin proves the `check`, `panel`, and `rule` interfaces end to end. The team's own machine-status plugin (and all real machine names, host addresses, and harness paths) lives strictly in `<team_dir>/plugins/machine_status.py`, never in the AEM repo. The AEM repo ships only the interface and a made-up example (`examples/plugins/lab_machines.py` using generic names `lab-a` and `lab-b`).

What a machine-status plugin does:
1. **Strictly read-only (only looks)**: inspects local process tables or read-only status sources; never wakes, restarts, cleans, or disturbs a running test or VM.
2. **Reports structured `MachineStatus` per machine**: `reachability` (`REACHABLE`, `ASLEEP`, `UNREACHABLE`, `UNKNOWN`), `in_use` and `in_use_by` (login session, running test, VM), `product_version` (build installed on it), `last_seen_at`, and `fresh_until`.
3. **Feeds `Machine` objects**: `ActionExecutor` persists `MachineStatus` in `MachineRepo`. `Machine.is_available()` refuses to hand out a task or job when the machine is asleep, unreachable, or in use, and states the concrete reason.
4. **Renders a dashboard panel**: its `Panel` extension displays each machine's reachability, use/holder, version, and last-seen age inside `DashboardView`.
5. **Wakes the holder on mid-run loss**: when a leased machine shifts from `REACHABLE` to `ASLEEP` or `UNREACHABLE`, `MachineDropRule` wakes the lease holder (member or lead) immediately.
6. **Replaces and deletes `checks` in `team.json`**: once migrated in Step 12, `checks` in `team.json`, `CheckSpec`, `CheckNoticeRule`, and the legacy check runner are deleted completely.

---

## 8. Views and Commands (`eng/views/`, `eng/cli/`)

### 8.1 Views on One Snapshot (`eng/views/`)

All human-facing and JSON outputs render from the same read-only `Snapshot` built by `SnapshotBuilder`. Dashboard sections implement one `Panel` ABC (`name`, `title`, `render(snap, width, height) -> list[str]`), and built-in panels register into `Registry.register_panel()` the same way `Panel` plugins do.

| View Class | Used By | Purpose |
|---|---|---|
| `SnapshotBuilder` | `Engine`, `StatusCmd`, `DashCmd`, `PluginManager` | Builds a read-only `Snapshot` from `UnitOfWork` or `ReadOnlySnapshotDb` (including fresh `MachineStatus`, `lead_screen_checks`, and `plugin_records`). |
| `TerminalCells` | `DashboardView` | Unicode width calculation (`clean`, `cells`, `cut`, `line`, `ago`, `share`, `panel`, `column`, `painted`, `plain`). Keeps the 2-cell emoji rule (`east_asian_width == 'W'`, no `\ufe0f`). |
| `Panel` (ABC) | `DashboardView` + `Registry` | Base interface for built-in panels (`LeadPanel`, `MembersPanel`, `TasksPanel`, `MachinesPanel`, `JobsPanel`, `TypedPanel`) and enabled `Panel` plugins. |
| `DashboardView` | `Engine` (embedded in `eng-mgr`) and `DashCmd` (`aem dash`) | Full-screen TUI with `HeaderBar` (including restart status if any) and panels pulled from `Registry.panels()`. `LeadPanel` shows red both after 3 unread wake tries and after 10 min blocked from typing (with the exact block reason). `JobsPanel` shows owner, what, next time, last result. Wraps `ScreenState` for fault banners and log-once error reporting. |
| `StatusTextView` | `StatusCmd` | Plain-text `aem status` output (members, tasks, machines with status/version, active jobs, enabled plugins). |
| `StatusJsonView` | `StatusCmd --json` | Machine-readable JSON preserving existing keys plus `"jobs"` and `"plugins"`. |
| `TaskDetailView` | `ShowCmd`, `NextCmd`, `AddCmd`, `EditCmd` | Renders task description, report commands, quiet/state-file hints, and audit history. |
| `StatsView` | `StatsCmd` | Renders `StatsReport` table (worked/waited/free/done/notices per hour). |
| `CheckinView` | `CheckinRule` | Formats the <= 15-line consolidated lead notice (`decide`, `give work`, `know`, `idle-ok/out`, `self`). |
| `NoticeFormatter` | `NoticesCmd`, `AuditLogRepo` | Formats one-line notices (`line_of`) and the <= 10-line `aem notices` summary (`short`). |

### 8.2 One Class per Command (`eng/cli/`)

`CliApp` registers all built-in `Command` classes in `Registry.commands()` (leaving the slot open for future `Command` plugin proxies living in `eng/cli/` that cannot override built-in names), builds `argparse` (preserving `parse_intermixed_args` for `idle-ok`, `hold-machine`, `out`, and `later`), resolves `TeamFolder` and caller identity (`--from` or `$TMUX_PANE`), calls `Supervisor.ensure_running()` (unless `init`, `config`, `run`, `dash`, `plugin try`, or `mode off`), runs `cmd.execute(ctx, args)`, and turns `DomainError` into `NOT DONE: <msg>`.

| Command Class | CLI Syntax | Notes |
|---|---|---|
| `InitCmd` | `aem init` | Creates team folder and `.gitignore`. |
| `ConfigCmd` | `aem config [FILE \| -]` | Validates via `ConfigValidator`, writes atomically, remembers tmux server. |
| `NextCmd` | `aem next [--task N]` | Assigns/presents task via `Team.assign_next()`, consumes ended log waits. |
| `ReportCmd` | `aem report TASK STATE LINE [--file F] [--keep] [--escalate]` | Calls `Task.report()`, handles look creation/return, offers next task unless over context limit. |
| `SaveCmd` | `aem save [--file F]` | Records `Handoff` for current member. |
| `LaterCmd` | `aem later [TASK HH:MM\|now --file F]` | Defers task via `Task.defer()`, creates wake `Schedule`, records handoff for clear. |
| `StopCmd` | `aem stop` | Prints timed-task safe-stop instructions for reserved member. |
| `EndWaitCmd` | `aem end-wait` | Prints instructions to end timers/background commands before clear. |
| `UntilCmd` | `aem until TASK --file LOG --match TEXT --by HH:MM` | Creates a one-shot `LogMonitor` attached to `TASK`. |
| `TakeCmd` | `aem take MACHINE TASK HH:MM` | Leases machine via `Machine.lease_to()`. |
| `FreeCmd` | `aem free MACHINE [--force]` / `aem free TASK WHY` | Releases machine lease or calls `Task.hand_back()`. |
| `AddCmd` | `aem add TITLE --kind K ...` | Creates a validated `Task` in `TaskQueue`. |
| `EditCmd` | `aem edit TASK ...` | Applies validated edits and state transitions via `Task.edit()`. |
| `AnswerCmd` | `aem answer TASK TEXT [--file F]` | Calls `Task.answer()`, immediately starts task if member & machine are free. |
| `OutCmd` | `aem out MEMBER [WHY] [--keep-context]` | Calls `Member.mark_out()` / `clear_out()`. |
| `IdleOkCmd` | `aem idle-ok MEMBER [--until HH:MM WHY \| --off]` | Calls `Member.mark_idle_ok()` / `clear_idle_ok()`. |
| `HoldMachineCmd` | `aem hold-machine MACHINE [WHY --until HH:MM \| --off]` | Calls `Machine.hold_for_lead()` / `release_hold()`. |
| `TeamCmd` | `aem team plan\|apply\|back [FILE]` | Plans/applies/reverts member renames, removals, and tmux window moves. |
| `ModeCmd` | `aem mode live\|dry\|off` | Switches `LoopMode`, verifies paths and tmux server on `live`. |
| `StatusCmd` | `aem status [--json] [--last N]` | Renders `StatusTextView`, `StatusJsonView`, or `rounds.log` tail. |
| `ShowCmd` | `aem show TASK` | Renders `TaskDetailView`. |
| `StatsCmd` | `aem stats [--hours N]` | Computes and renders `StatsView`. |
| `DashCmd` | `aem dash [--watch]` | One-shot read-only `DashboardView` snapshot by default; optional `--watch` foreground viewer (exits on `q`, never a background daemon). |
| `NoticesCmd` | `aem notices [--json]` | Prints unread lead notices (plus `db_fault.txt` if SQLite is broken), marks them read, resets lead-wake retries, and exits immediately. Sole lead notice command once `aem wait` is deleted in Step 10. |
| `RunCmd` | `aem run [--rounds N]` | Runs `Supervisor` (or single-process `Engine` directly when `--rounds N` is passed in tests). |
| `JobCmd` | `aem job run\|list\|show\|log\|pause\|resume\|cancel ...` | Manages hosted background `Job`s (`--file`, `--stdin`, `-- <cmd>`, `--at`, `--in`, `--every`, `--daily`, `--until`, `--max-runs`, `--wake`, `--cwd`, `--timeout`, `--machine`). |
| `MonitorCmd` | `aem monitor add\|list\|pause\|resume\|cancel ...` | Manages standalone `LogMonitor` and `CommandMonitor` items. |
| `ScheduleCmd` | `aem schedule add\|list\|pause\|resume\|cancel ...` | Manages standalone `Schedule` items that fire a job or wake a member/lead. |
| `PluginCmd` | `aem plugin list\|try\|enable\|disable\|new ...` | Lists team plugins, tests a plugin on a read-only DB copy (`try`), enables/disables with SHA-256 pinning (lead-only, hot-reloaded), or scaffolds a working plugin + test (`new KIND NAME`). |

Improved `aem job` subcommand grammar:
```text
aem job run [--name LABEL] [--cwd DIR] [--timeout 30m] [--machine M]
            [--at HH:MM | --in 20m | --every 10m | --daily 02:00]
            [--until HH:MM] [--max-runs N]
            [--wake always|fail|never | --wake-match TEXT]
            (--file PATH [-- ARGS...] | --stdin | -- CMD [ARGS...])
aem job list [--all]
aem job show ID
aem job log ID [--run N] [--tail 50]
aem job pause ID | resume ID | cancel ID
```
Note: `--wake-match TEXT` avoids argparse ambiguity between a 1-arg `--wake fail` and a 2-arg `--wake match "FAILED"` (while still accepting `--wake match TEXT` as an alias for convenience).

---

## 9. Design Patterns: Used vs Left Out

### Patterns Used (and Why)

| Pattern | Where Used | Concrete Payoff |
|---|---|---|
| **Rich Domain Model + Value Objects** | `domain/` (`Task`, `Member`, `Machine`, `Team`, `Timestamp`, `Lease`, `Quota`, `ContextSize`) | Enforces every invariant in one place. Eliminates loose dicts and lets the entire domain run in memory without SQLite, files, or tmux. |
| **Explicit State Machine** | `Task`, `Job`, `Notice` | Only entity methods transition state. Illegal transitions raise `InvalidTransition` at the point of call instead of corrupting rows. |
| **Repository + Unit of Work** | `store/` (`Database`, `UnitOfWork`, 8 repos) | Confines all SQL to one package. Guarantees one `BEGIN IMMEDIATE` transaction across `eng.db` and shared `machines.db`. |
| **Adapter + Strategy (`Agent`)** | `agents/` (`Agent` ABC -> `ClaudeAgent`, `AgyAgent`, `FakeAgent`) | Uniform interface for probing and action delivery across Claude Code, external tools, and pure in-memory tests. |
| **Polymorphic Composition (`Timed`, `Payload`, `Trigger`, `WakePolicy`)** | `domain/timed.py` | Combines 3 payload types, 5 trigger types, and 4 wake modes orthogonally with small single-purpose classes and zero combinatorial explosion. |
| **Rule Engine + CQS** | `rules/` (`Rule.evaluate(Snapshot) -> list[Action]`) + `ActionExecutor` | Breaks the 191-line `of_member` and 115-line `decide_notify` into small, pure, independently testable rules. All side effects happen in one auditable place. |
| **Single-Loop Event Queue (Reactor)** | `engine/queue.py`, `engine/engine.py` | One process and one `heapq` clock drive rounds, timers, monitors, schedules, hosted jobs, and dashboard ticks. No duplicate loops. |
| **Command Pattern** | `cli/` (one `Command` class per subcommand) | Replaces the 153-line `parser()` + `do()` switchboard with small, isolated command classes. |
| **Read-Model / Snapshot Projection** | `views/` (`Snapshot` -> `StatusTextView`, `StatusJsonView`, `DashboardView`) | One read path feeds every display. `aem dash` and `aem status` can never drift on what "working" or "free" means. |
| **Supervisor Pattern** | `engine/supervisor.py` | Keeps restart, stall-detection, and backoff logic outside `Engine` so a wedged or crashed engine is reliably recovered in window `eng-mgr`. |
| **Unified Registry + Process-Isolated Proxy** | `plugins/` (`Registry`, `PluginRunner`, `Plugin*Proxy`) | Built-in parts and team plugins implement the exact same ABCs and register in one `Registry`. Child-process JSON proxies make Python timeouts and DB/tmux isolation real without inventing a second mechanism. |

### Patterns Left Out (and Why)

| Pattern Left Out | Why It Earns Nothing Here |
|---|---|
| **In-Process Dynamic Plugin Loading (`importlib` in `Engine`)** | Python threads cannot be killed on a hang, and in-process code could import `sqlite3` or `Tmux`. Process-isolated JSON proxies are safer and only ~120 lines. |
| **Event Bus / Pub-Sub Broker** | Single process with direct `Rule -> Action -> ActionExecutor` flow. A bus only hides control flow and complicates debugging. |
| **ORM / Active Record** | Stdlib only, ~20 small SQLite tables, explicit `ATTACH` and `BEGIN IMMEDIATE` semantics. Handwritten SQL in repositories is simpler, faster, and transparent. |
| **Dependency Injection Container** | Plain constructor injection wired in one 30-line `AppContext` factory is easy to read and statically traceable. |
| **Abstract Factory Hierarchy** | One 10-line `AgentFactory.build()` function is enough. |
| **AsyncIO** | `sqlite3` is synchronous, rounds run every 60s, and subprocesses are small. One `heapq` loop + bounded worker threads for parallel checks/sends is much simpler than viral `async/await`. |
| **Singleton / Module Globals** | Globals like `loop.ME`, `eng._warned_free_ok`, and mutating `os.environ["ENG_DIR"]` make tests brittle. Explicit instances (`TeamFolder`, `Supervisor`, `Engine`) are cleaner. |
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
| `value` | `deleted` (replaced by typed Repository methods; `loop` table dropped in v7) |
| `keep` | `store.notice_repo.NoticeRepo.insert_if_new` |
| `remember_tmux` | `store.engine_repo.EngineStateRepo.remember_tmux` |
| `scan_log` | `engine.log_scanner.LogScanner.scan` |
| `apply_untils` | `domain.timed.LogMonitor.apply_scan` + `TimedRepo.save_monitor` |
| `one_round` | `engine.engine.Engine.run_round` |
| `prepare_send` | `engine.executor.ActionExecutor._prepare_send` |
| `_run_cmd` | `agents.process.ProcessRunner.run_bounded` |
| `due_checks` | `rules.checks` (Steps 6 to 11), then `deleted` in Step 12 (replaced by `Check` plugin) |
| `check_input` | `engine.engine` (Steps 8 to 11), then `deleted` in Step 12 (replaced by `PluginRunner` snapshot input) |
| `run_one_check` | `engine.engine` (Steps 8 to 11), then `deleted` in Step 12 (replaced by `PluginRunner`) |
| `run_checks` | `engine.engine` (Steps 8 to 11), then `deleted` in Step 12 (replaced by `PluginManager`) |
| `parse_check_output` | `rules.checks` (Steps 6 to 11), then `deleted` in Step 12 (replaced by `MachineStatus`) |
| `busy_resources` | `store.machine_repo.MachineRepo.load_machines` (via `MachineStatus` from Step 12) |
| `apply_checks` | `rules.checks.CheckNoticeRule.evaluate` (Steps 6 to 11), then `deleted` in Step 12 |
| `invoke_send` | `agents.agy.AgyAgent._invoke_send` |
| `run_send` | `engine.executor.ActionExecutor._run_send` |
| `act` | `engine.executor.ActionExecutor._deliver_typed` |
| `save` | `cli.work.SaveCmd.execute` + `Member.record_handoff` |
| `run` | `engine.supervisor.Supervisor.run` + `engine.engine.Engine.run` |
| `same` | `engine.engine.Engine._lock_intact` |
| `mode` | `cli.admin.ModeCmd.execute` |
| `pid_alive` | `agents.process.ProcessTable.pid_alive` |
| `waiter_alive` | `deleted` in Step 10 (temporary on `NoticeRepo` until `aem wait` is removed) |
| `lead_waiting` | `store.notice_repo.NoticeRepo.lead_waiting_summary` |
| `lead_not_listening` | `views.snapshot_builder.SnapshotBuilder._lead_unheard` |
| `wake_lead` | `rules.lead_wake.LeadWakeRule.evaluate` + `ActionExecutor._wake_lead` |
| `wait` | `deleted` in Step 10 once `LeadWake` + `aem notices` is proven (no second polling loop) |
| `told` | `store.notice_repo.NoticeRepo.mark_told_and_reset_wake` (used by `NoticesCmd`) |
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
| `watch` | `views.dashboard.TerminalLoop.run` (optional foreground `aem dash --watch` viewer only; `aem dash` defaults to one-shot, and `aem run` uses `DashboardThread`) |
| `keys_quiet` | `views.dashboard.TerminalLoop.keys_quiet` |
| `beside` | `deleted` (`Engine` renders `DashboardView` in `DashboardThread` in window `eng-mgr`; no second dash process) |

### 10.7 `eng/lead_wake.py` (9 methods on `LeadWake`)

| Today's Method | Target Class / Method (or `deleted`) |
|---|---|
| `LeadWake.pid_alive` | `agents.process.ProcessTable.pid_alive` |
| `LeadWake.waiter_alive` | `deleted` in Step 10 (temporary until `aem wait` is removed) |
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

### Where Self-Healing, Plugins, and Hosted Jobs Land
- **Steps 0 to 3 (Domain first):** build the pure OOD domain (`values`, `Task`, `Machine`, `Notice`, `Member`, `TaskQueue`, `Team`, `ConfigValidator`, `ShufflePlan`) before any repository exists, so repositories return real entities from day one with zero throwaway dicts.
- **Step 4 (Store in ONE atomic step, v7):** builds `Database`, `UnitOfWork`, and all repositories, migrates all 43 `loop` keys into typed tables, cuts over every caller (including `eng/lead_wake.py`), and runs `DROP TABLE loop` in the same v7 transaction. No intermediate version writes to both `loop` and typed tables.
- **Steps 5 to 9 (Agents, Rules + Executor group by group, Engine, Views & CLI):** build `agents/` + tiny 40-line `Registry` (Step 5), then build `Rule`s and `ActionExecutor` together in vertical slices by rule group (Steps 6, 7, 8) so every step deletes its replaced `loop.py` code immediately while keeping all tests green, then `views/` (`DashboardThread`) + `cli/` (Step 9).
- **Step 10 (Self-Healing Part B + delete `aem wait`, v8):** builds `Supervisor` (monotonic/sleep-safe stall detection, `supervisor.beat`, safe `remain-on-exit`/`respawn-pane`), DB-fault lead alert, and drops `aem wait` + `lead_waiter` once `LeadWake` is proven.
- **Step 11 (Plugin Runtime, Sandbox & CLI, v9)** and **Step 12 (Machine Status Plugin & delete `checks`, v10):** build on the `Registry` from Steps 5 to 9 and remove legacy `checks` before `Monitor` is built.
- **Steps 13 and 14 (`Timed`, `Monitor`, `Schedule`, and Hosted `Job`s, v11 & v12):** build on `Engine`'s single `EventQueue` while keeping `machines.db`'s 5-column `machine_use` table untouched.

### Step List

| Step | Job (<= 2h) | What Is Built | Old Code Deleted | Live Data / Test Check |
|---:|---|---|---|---|
| **0** | Baseline + arch guardrails | Start from `wake-lead-1161` (including 1173 lead-screen fix) merged to `main`. Add `tests/test_arch.py` with ratchet checks (stdlib-only, layer rules, SQL/cycle/length/plugin/guard gates tightened in later steps). | None | All test files green. |
| **1** | Domain values, enums, and errors | Create `domain/errors.py` and `domain/values.py` (`TaskState`, `ReportKind`, `NoticeMark`, `ActionKind` incl. `WAKE_LEAD` & `WAKE_JOB`, `LoopMode`, `AgentState`, `ScreenState`, `ScreenCheck`, `MachineReachability`, `PluginKind`, `PluginStatus`, `JobState`, `WakeMode`, `Timestamp`, `Duration`, `ClockTime`, `QuietWindow`, `ContextSize`, `Quota`, `Lease` incl. `other_team_missing`, `FixedLine`, etc.). Add pure unit tests. | Delete `No`, `clock`, `hm`, `quiet_window`, `wait_time`, `mins`, `whole`, `words`, `numbers`, `line` from `eng.py`/`loop.py`. | No DB change. All tests green. |
| **2** | Core domain entities (`Task`, `Machine`, `Notice`, `Report`) | Create `domain/task.py`, `domain/machine.py` (with `other_team_exists` / `Lease.other_team_missing`), `domain/notice.py`. Add pure in-memory domain tests (< 0.1s, zero SQLite). | Delete pure non-DB helpers (`is_look`, `_nogo_urgent`, `notice`, text checks in `checked`, pure transition rules in `new_state`) from `eng.py`/`loop.py`. | No DB change. All tests green. |
| **3** | `Member`, `TaskQueue`, `Team`, `ConfigValidator`, `ShufflePlan` | Create `domain/member.py`, `queue.py`, `team.py`, `config.py`, `shuffle_plan.py` with pure unit tests covering selection order, `first`/`takes_first`, `rest_minutes`, config validation, stats, and team shuffle planning. | Delete pure non-DB helpers (`faults`, `names_in`, `called`, `lead_only`, `spans`, `union`, `cut`, `plain`, `member`, `leaves`, `heard_of`, `news`). | **Enable hard `test_domain_is_pure` in `test_arch.py`.** No DB change. All tests green. |
| **4** | Store layer & ONE atomic v7 migration (cut over all callers + drop `loop`) | Create `store/db.py` (`TeamFolder`, `Database`, `UnitOfWork`, `ReadOnlySnapshotDb`), `store/migrations.py`, and repositories (`TaskRepo`, `TeamRepo`, `MachineRepo`, `NoticeRepo`, `TimedRepo`, `EngineStateRepo`, `AuditLogRepo`) returning real `domain/` entities. Single **v7** transaction creates all typed tables (incl. `member_runtime.last_session_id` / `session_changed_at` and `lead_wake_blocked_*`), copies all 43 live `loop` keys into them, and runs **`DROP TABLE loop`**. Cut over all callers (`eng.py`, `loop.py`, `dash.py`, `eng/lead_wake.py`, and tests). | **Delete `eng/shuffle.py`**, `eng.data()`, `SCHEMA`, `UPGRADE`, `tidy()`, `dash.copied()`, `loop.value()`, `eng.col()`, `get()`, `put()`, `insert()`, `note()`, procedural task/machine/pick DB helpers (`start`, `settle`, `set_lists`, `hold`, `no_machine`, `in_use`, `held`, `pick`, `blocked`, `not_for`, `misfit`), and **ALL SQL from `eng.py`, `loop.py`, `dash.py`, and `eng/lead_wake.py` (all 5 SQL sites)**. | **Enable hard `test_no_sql_outside_store` in `test_arch.py`.** Live v6 `eng.db` upgrades to v7 with zero data loss; no dual-write version exists. All tests green. |
| **5** | `Tmux`, `InputLineGuard`, `Agent`s (with 1173 screen check), + tiny `Registry` | Create `agents/` (`tmux.py` with `remain-on-exit` + `respawn-pane`, `process.py`, `guard.py` with runtime `isinstance(fixed_line, FixedLine)` check, `locator.py`, `transcript.py`, `base.py`, `claude.py`, `agy.py` with fail-closed `answer_send` + `InputLineGuard` for wakes, `fake.py`, `factory.py`) plus 40-line `plugins/registry.py` registering built-in agents. Shrink `eng/type_line.py`. | **Delete `eng/window.py` completely** and `look`, `asked`, `sessions`, `tops`, `signs`, `placed`, `claude`, `last_step`, `_run_cmd`, `invoke_send` from `loop.py`. | **Enable `test_only_guard_calls_send_literal` in `test_arch.py`.** All tmux, `fake_member.py`, lead-busy-screen, and `type_line.py` tests green. |
| **6** | Rules Group 1 + `ActionExecutor` foundation | Create `rules/snapshot.py`, `rules/actions.py`, `rules/base.py` (`Rule`, `Check`), `rules/ruleset.py`, and `engine/executor.py` (notice persistence, state updates, audit logging). Create & register Group 1 rules: `ReportRule`, `OvertimeRule`, `MachineHoldRule`, `P1BusyMachineRule`, `TimedMachineBlockRule`, `BottleneckRule`, `CheckNoticeRule` (legacy bridge until Step 12). Wire `loop.one_round()` to execute Group 1 through `RuleSet` + `ActionExecutor`. | Delete `of_reports`, `of_time`, `of_machine_holds`, `of_p1_busy`, `of_timed_machine`, `of_bottleneck`, `apply_checks` from `loop.py`. | **Enable hard `test_rules_have_no_io` in `test_arch.py`.** Pure rule tests + all existing tests green. |
| **7** | Rules Group 2 + `ActionExecutor` delivery | Create & register Group 2 rules: `MemberHealthRule`, `MemberTimerRule`, `MemberContextRule`, `OutMemberClearRule`, `MemberRenameRule`, `MemberUntilRule`, `MemberWorkRule`, `TimedReservationRule`, `JamRule`, `CheckinRule`. Complete `ActionExecutor` delivery (`DeliverAction` with retry-bucket `remind` + `session_changed_at` fence, `EmitCheckin`, `SkipCheckin`, etc.). Wire `loop.one_round()` to execute Group 2 through `RuleSet` + `ActionExecutor`. | Delete `judge`, `of_member`, `of_out_member`, `prepare_timed`, `of_jams`, `checkin`, `decide_notify`, `collect_batch`, `act`, `prepare_send`, `run_send` from `loop.py`. | All `test_loop`, `test_jams`, `test_checkin`, `test_ctx`, `test_idle_ctx`, `test_send`, `test_window` green. |
| **8** | `LeadWakeRule`, `Engine`, `EventQueue` + delete `loop.py` & `lead_wake.py` | Create `LeadWakeRule`, `TmuxRestartRule`, `ActionExecutor._wake_lead` (`FixedLine` `Run: ... eng.py notices`, under-lock `session_id` + `tmux` server ID re-check, `InputLineGuard` / `answer_send` fail-closed), `engine/queue.py` (`EventQueue`), `engine/log_scanner.py`, and `engine/engine.py` (`Engine` reading directly on `PRAGMA data_version` + `BEGIN DEFERRED`, no 2s DB copies). Keep minimal temporary `aem wait` adapter only until Step 10 proves `LeadWake`. | **Delete `eng/loop.py` and `eng/lead_wake.py` completely.** | **Enable hard `test_no_import_cycles` in `test_arch.py`.** All tests green (including race and live-tmux tests). |
| **9** | Views (`Panel` ABC, `DashboardThread`, `Status*`, `StatsView`) + `cli/` Command classes | Create `views/` (built-in panels in `Registry`, red 10-min blocked alarm on `LeadPanel`, non-blocking `DashboardThread` inside `Engine` reading swapped `Snapshot`) and `cli/` (`Command` ABC, built-in commands in `Registry`, preserving `parse_intermixed_args` for `idle-ok`, `hold-machine`, `out`, `later`). `aem dash` defaults to one-shot snapshot (optional `--watch` foreground viewer). Shrink `eng/eng.py` to 15 lines. | **Delete `eng/dash.py` and `dash.beside()`.** Delete all old CLI/formatting code from `eng.py`. | **Enable hard function-length (<= 50L) and file-length (<= 350L) checks in `test_arch.py`.** All test suites green. |
| **10** | **Self-Healing (Part B) + delete `aem wait` (`v8`)** | Create `engine/supervisor.py`: monotonic + sleep-jump-safe 3-min stall watchdog (touching `heartbeat` even in `mode off`), exponential backoff, `supervisor.beat` + verified-PID hung-supervisor recovery in CLI `ensure_running()`, safe `remain-on-exit`/`respawn-pane` in `eng-mgr` (never `send-keys`), 2-round SQLite fault -> `db_fault.txt` + direct in-memory `LeadWake`, cleared-task / repeated-idle recovery. Once `LeadWake` is proven, run migration **v8** (`DROP TABLE IF EXISTS lead_waiter`). | **Delete `aem wait`** (temporary waiter code, `lead_waiter` table, `lead_waiter_alive` checks) and any bare `run` loop shortcut. | New tests: Mac sleep jump does not kill `Engine`, stalled `Engine` restarted, hung `Supervisor` recovered by verified PID, `ensure_running()` never uses `send-keys`, 2-round DB fault wakes lead via `db_fault.txt`, `mode off` stays off, cleared main/side task & repeated idle reminders pass typing fence. |
| **11** | **Plugin Runtime, Sandbox & CLI (`v9`)** | Build `plugins/` (`ast_guard.py`, `sdk.py`, `worker.py`, `runner.py`, `proxies.py` for v1 kinds `check`, `rule`, `panel`, `manager.py`), `PluginStateRepo`, migration **v9** (`plugin_state`), `ConfigValidator` plugin schema checks, `PluginCmd` (`list\|try\|enable\|disable\|new`), and made-up `examples/plugins/lab_machines.py`. | None (wires directly into `Registry` built in Steps 5 to 9). | **Enable `test_plugin_isolation` in `test_arch.py`.** New tests: hang cut off by killpg timeout, 3-fault auto-disable + `NOW` notice, SHA-256 edit lock-out, `try` zero-write on `ReadOnlySnapshotDb` copy, hot-reload enable/disable, schema errors, `new` scaffold passes its own test, `PluginRunner` allowlisted `env` + neutral `cwd`, plugin `DeliverAction`/`WakeLeadAction` rejected. |
| **12** | **Machine Status Plugin & Delete `checks` in `team.json` (`v10`)** | Add `MachineStatus` on `Machine`, `MachineDropRule` (wakes lease holder when a leased machine drops mid-run), `machine_status` table (migration **v10**), and full `lab_machines.py` example covering reachability, in-use/by-what, version, last-seen, and dashboard panel. Move the real team's machine check into `<team_dir>/plugins/machine_status.py` (outside the AEM repo). | **Delete `checks` in `team.json`**, `CheckSpec`, `CheckNoticeRule`, legacy `run_checks` plumbing, and drop `monitor_busy_state` / `monitor_tell_dedup` in v10. | Live DB upgrades to v10. Tests prove unavailable/asleep/in-use machine blocks handout with reason, mid-run drop wakes holder, panel renders, read-only behavior, and legacy `checks` key is rejected by `ConfigValidator`. |
| **13** | **`Timed` base + `Monitor` & `Schedule` (`v11`)** | Create `domain/timed.py` (`Timed`, `Monitor`, `LogMonitor`, ad-hoc `CommandMonitor`, `Schedule`, `Trigger`s registered in `Registry`, `WakePolicy`). Migration **v11** adds `schedule` table and extends `monitor`. Wire `TIMED_FIRE` directly on `Engine`'s `EventQueue` (reloaded on `PRAGMA data_version` changes; no duplicate rule). Add `MonitorCmd` and `ScheduleCmd`; back `aem until` and `aem later` with `Monitor` and `Schedule`. | Delete special-case `until` and `later` timer plumbing replaced by `Timed`. | Live DB upgrades to v11. All `test_until`, `test_timer_1037`, `Monitor`, and `Schedule` tests green. |
| **14** | **Hosted `Job`s + `JobRunner` + `ShellGate` + Dashboard Jobs panel (`v12`)** | Add `Job(Timed)`, `Payload` (`Command`, `Script`, `ScriptFile`), `JobRun`, `ShellGate`, `engine/job_runner.py`, `engine/job_shim.py`, `cli/job_cmd.py`, `JobsPanel` in `Registry`, and fail-closed `ActionKind.WAKE_JOB` delivery (`InputLineGuard` / `answer_send`, never `send`). Migration **v12** adds `job` and `job_run` in `eng.db` and `CREATE TABLE IF NOT EXISTS use.job_machine_use` in `machines.db` (**keeping `use.machine_use`'s 5 columns unchanged**). | None (purely additive on top of `Timed`, `Registry`, and `EventQueue`). | Full test coverage: `Command`/`Script`/`ScriptFile` (missing & changed), all 5 triggers, downtime single-catchup, skip-if-running, process-group cancel/timeout, restart re-adoption, `ShellGate` refusal, `machines.db` 5-column compatibility with older teams, log cleanup, dashboard Jobs panel. |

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
| `test_layer_direction` | Import graph of `eng/`. | Enforces the DAG in Section 2 (`domain` <- `rules`/`store`/`agents` <- `views` <- `plugins` <- `engine` <- `cli`), and verifies `plugins/` never imports `store`, `agents.tmux`, `engine`, or `cli`. |
| `test_plugin_isolation` | `eng/plugins/`, `examples/plugins/`, `aem plugin new` templates, and `PluginAstGuard` / `PluginRunner` / `ActionExecutor` unit tests with hostile plugin samples. | Fails if any plugin code or plugin host module imports `sqlite3`, `eng.store`, `eng.agents.tmux`, `eng.engine`, or `eng.cli`, invokes `tmux` via subprocess, or opens `.db` files directly. Also tests that `PluginAstGuard` rejects those patterns at `try`/`enable` time, `PluginRunner` passes an allowlisted `env` and neutral temp `cwd`, and `ActionExecutor` rejects `DeliverAction` and `WakeLeadAction` from plugins. |
| `test_function_length_cap` | Every `FunctionDef` / `AsyncFunctionDef` in `eng/`. | Hard cap: **50 lines** (excluding leading docstring). Fails with `file:line func_name (N lines > 50)`. |
| `test_file_length_cap` | Every `.py` file in `eng/`. | Hard cap: **350 lines**. Fails with `file (N lines > 350)`. |
| `test_stdlib_only` | All non-local imports in `eng/`. | Every top-level module name must be in `sys.stdlib_module_names`. |
| `test_only_guard_calls_send_literal` | All calls to `Tmux.send_literal` across `eng/`. | Asserts `Tmux.send_literal` is called ONLY inside `eng/agents/guard.py`. Runtime `isinstance(fixed_line, FixedLine)` check inside `InputLineGuard.type_safely()` guarantees no raw string or free text can reach a pane. |
| `test_emoji_two_cells` | `eng/views/dashboard.py` and `eng/views/cells.py`. | Preserves the `dash` invariant: every `So` symbol (excluding box-drawing `─│╭╮╰╯`) has `east_asian_width == "W"`, and `\ufe0f` never appears. |
