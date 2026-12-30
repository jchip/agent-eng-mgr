# Rewrite review

The separation in [architecture.md](architecture.md) is useful. Task decisions can be tested without tmux or SQLite, storage can enforce machine exclusion across teams, and the dashboard can stay read-only. The numbered migration plan still needs changes before it can replace a running installation.

## Findings and decisions

| Risk | Evidence and implementation |
|---|---|
| Typing into a reassigned pane | A lead-only configuration could lack a tmux server pin. An unavailable server could also skip comparison. The loop now pins lead panes, rechecks configuration, server and session under the write lock, and declines delivery on missing evidence. Only the guard sends tmux keys and it requires a validated fixed line. |
| Losing a machine lease | An older client uses `INSERT OR REPLACE` on `machine_use` and has no knowledge of jobs. A second table alone leaves both writers able to claim a machine. Reciprocal SQLite triggers reject conflicting inserts and updates. A team with a leased machine cannot change the shared database or remove the machine. |
| Restarting an answered task | The old code kept the waiting task in memory after saving it as ready. The new transition check exposed that stale record. The answer path now reloads it before starting work. |
| Running untrusted work | A command may include a script or interpreter. Hosting requires a lead-configured wrapper that enforces policy on the final arguments. Exit 126 signals refusal. |
| Stopping someone else's process | A stale PID or heartbeat cannot establish ownership. A detached helper supervises only the process group it starts. Recovery checks a per-run lock and exit record. If ownership is uncertain, the lead gets a notice and any lease stays reserved for manual investigation. |
| Losing data in the proposed v7 conversion | Section 4.4 omits the request ID, member, request time and end time used by log waits. Old `seen` entries lack timestamps. Expired idle markers can outlive the corresponding details. Preserve these fields and allow unknown historical values before removing `loop`. |
| Sending a lead wake on a database fault | The proposed no-commit wake cannot confirm current mode, pin and delivery state. Keep those checks mandatory. Surface database failures through the dashboard and logs. |

## What is running

- `domain/` contains task and report transitions, queue ordering, member eligibility and rest, lease and machine checks, config validation, notice constraints, timing and fixed input. Existing commands call these rules.
- `store/` owns transactions, migrations, dashboard copies and machine and timed-request storage. The team database remains at version 6 with `loop` intact. The first request adds `timed` and `job_run`. Opening the shared database for writing adds `job_machine_use` and the exclusion triggers while retaining all five columns of `machine_use`.
- `eng run` polls for pending work between team rounds. The scheduler reads log files before taking a write lock, rechecks live mode and state under the lock, and commits a command claim before launching it. One request has at most one active run. Log monitors report one match per matching scan. A restart catches up once per due request.
- The [dashboard](../README.md#dashboard) supports keyboard navigation, scrollable details, leads, and a combined Timers pane. A screen timer without recorded command metadata shows the observed deadline only. The terminal view still runs in a separate process.
- `tests/test_arch.py` checks imports, purity, SQL placement and size in migrated modules. It checks the tmux send site across the program. The original modules still contain SQL and cross-imports.

## Remaining work

1. Complete the v6 data inventory and rehearse v7 against populated temporary databases. Include queued notifications, expired markers, active waits, hosted jobs and old clients sharing machines. Verify rollback before retiring the old accessors.
2. Finish moving task storage, agent discovery, rules, delivery and CLI commands out of the original modules. Replace polling with the planned event queue. Keep `eng wait` and project checks usable until their replacements cover current callers.
3. Require proof of ownership for supervisor recovery and report faults outside member panes. Define an enforceable plugin isolation boundary before loading team code.
4. Member completion messages currently wait for normal task interaction. Immediate job wakes still need a fixed, guarded delivery path for each agent type. Add run history, skipped-run accounting, and a retention policy consistent with the repository's prohibition on automatic deletion. Logs and scripts currently accumulate.

## Verification

Run `python3 -m unittest discover tests` with tmux available. Tests use temporary teams. The dashboard suite exercises a private tmux server and pseudo-terminals, including the embedded dashboard. The timed suite covers mode changes, pauses, deadlines, log offsets, gate refusal, restart, cancellation, timeout, changed files and missing handoff records. The machine tests exercise an older writer directly against the shared schema.
