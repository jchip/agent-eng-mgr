# Rewrite review

This review covers behavior through database version 7. The [architecture plan](architecture.md) describes the broader rewrite, which is still in progress.

**Before upgrading**, stop writers and hosted jobs across teams sharing leases. Take a consistent offline backup of the team folder, machine database, SQLite sidecars and referenced files. Preserve it and rehearse on isolated copies. For [offline rollback](state-v7.md), quiesce writers and jobs again, convert a separate v7 copy into a new v6 file and verify integrity, work and leases. Restore with the original team identity, matching machine database and v6 client.

## Findings and decisions

| Risk | Evidence and implementation |
|---|---|
| Typing into a reassigned pane | A lead-only configuration could lack a tmux server pin. An unavailable server could also skip comparison. The loop now pins lead panes, rechecks configuration, server and session under the write lock, and declines delivery on missing evidence. Only the guard sends tmux keys and it requires a validated fixed line. |
| Losing a machine lease | An older client uses `INSERT OR REPLACE` on `machine_use` and has no knowledge of jobs. A second table alone leaves both writers able to claim a machine. Reciprocal SQLite triggers reject conflicting inserts and updates. A team with a leased machine cannot change the shared database or remove the machine. |
| Restarting an answered task | The old code kept the waiting task in memory after saving it as ready. The new transition check exposed that stale record. The answer path now reloads it before starting work. |
| Running untrusted work | A command may include a script or interpreter. Hosting requires a lead-configured wrapper that enforces policy on the final arguments. Exit 126 signals refusal. |
| Stopping someone else's process | A stale PID or heartbeat cannot establish ownership. A detached helper supervises only the process group it starts. Recovery checks a per-run lock and exit record. If ownership is uncertain, the lead gets a notice and any lease stays reserved for manual investigation. |
| Losing data during conversion | The first write copies runtime state into typed tables and verifies it before dropping `loop`. This preserves log wait identifiers and times, old `seen` entries without timestamps and idle markers without details. Failure rolls back the transaction. The dashboard converts v6 in memory. |
| Sending a lead wake on a database fault | Delivery requires current mode, pin and delivery state. Keep these checks mandatory during recovery. |

## What is running

- `domain/` contains task and report transitions, queue ordering, member eligibility and rest, lease and machine checks, config validation, notice constraints, timing and fixed input. Existing commands call these rules.
- `store/` owns transactions, migrations, dashboard copies and lease storage. The shared database retains the five-column task lease format alongside job leases and exclusion triggers.
- The detached [supervisor](../README.md#engine-recovery) holds the team lock through terminal loss and engine restarts. On exit or 45 seconds without progress it waits for the old engine to exit before replacing it. Recovery sends the lead one notice. Use `eng run --stop` to shut down.
- Continuous `eng run` queues [deadlines](event-queue.md) for team rounds every 15 seconds and timed work as due. A one-second probe detects changes to the database, configuration, leases and job results. Restart rebuilds deadlines and catches up once per due request. Finite runs check timed work once per round.
- The scheduler scans logs before taking the write lock, rechecks live mode and state under lock and commits a claim before launch. Each request has at most one active run. Hosted output is capped at 1 MiB per run. `log ID` reads the last 64 KiB. Literal wake matching continues past truncation.
- In live mode, a team round can wake an eligible idle member with one guarded `eng next` for pending job or monitor results. External senders require `answer_send`. Results remain available through normal task interaction. Lead requests and uncertain outcomes go to the lead inbox.
- [Machine plugins](../README.md#project-checks) are opt-in, display-only JSON. Limits are eight plugins, 64 KiB per file, 128 machines per snapshot and 64 statuses per mapping. Observations older than five minutes expire. Trusted project checks run unsandboxed and can block allocation.
- The [dashboard](../README.md#dashboard) groups timers and shows plugin status. The Tasks summary shares space across open groups, filling spare rows with today's completions since local midnight, newest first. Focus Tasks with `b` to browse every row. Selection follows remaining open work on completion, preserves open details and respects a manually selected history row.
- `tests/test_arch.py` checks imports, purity, SQL placement and size in migrated modules and the tmux send site across the program.

## Remaining work

1. Continue separating remaining CLI and loop responsibilities while preserving existing callers and the populated migration rehearsal.
2. Monitor disk use across runs. Per-run caps leave total storage unbounded. Use [manual archival](../README.md#timed-requests) for eligible files listed by `eng job archive-list --from lead`. The command leaves the files in place.

## Verification

Run `python3 -m unittest discover tests` with tmux available. Tests use temporary teams. The dashboard suite exercises a private tmux server and pseudo-terminals, including the embedded dashboard. The timed suite covers mode changes, pauses, deadlines, log offsets, gate refusal, restart, cancellation, timeout, changed files and missing handoff records. The machine tests exercise an older writer directly against the shared schema.
