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
- The detached [supervisor](reference.md#engine-recovery) holds the team lock through terminal loss and engine restarts. On exit or 45 seconds without progress it waits for the old engine to exit before replacing it. Recovery sends the lead one notice. Use `aem run --stop` to shut down.
- Continuous `aem run` queues [deadlines](event-queue.md) for team rounds every 15 seconds and timed work as due. A one-second probe detects changes to the database, configuration, leases and job results. Restart rebuilds deadlines and catches up once per due request. Finite runs check timed work once per round.
- The scheduler scans logs before taking the write lock, rechecks live mode and state under lock and commits a claim before launch. Each request has at most one active run. Hosted output is capped at 1 MiB per run. `log ID` reads the last 64 KiB. Literal wake matching continues past truncation.
- In live mode, a team round can wake an eligible idle member with one guarded `aem next` for pending job or monitor results. External senders require `answer_send`. Results remain available through normal task interaction. Lead requests and uncertain outcomes go to the lead inbox.
- [Machine plugins](reference.md#project-checks) are opt-in, display-only JSON. Limits are eight plugins, 64 KiB per file, 128 machines per snapshot and 64 statuses per mapping. Observations older than five minutes expire. Trusted project checks run unsandboxed and can block allocation.
- The [dashboard](reference.md#dashboard) groups timers and shows plugin status. The Tasks summary shares space across open groups, filling spare rows with today's completions since local midnight, newest first. Focus Tasks with `b` to browse every row. Selection follows remaining open work on completion, preserves open details and respects a manually selected history row.
- `tests/test_arch.py` checks imports, purity, SQL placement and size in migrated modules and the tmux send site across the program.

## Round and assistant boundaries

A team round needs a stable view of the team and current information at the point of delivery. Those are separate requirements. The round uses an observation for planning, then rechecks the live target before sending.

| Change | Where it belongs | Test to run first |
| --- | --- | --- |
| Collect a new fact about a member | The assistant's probe and the shared observation contract | `test_assistant_adapters` |
| Decide whether a session has done work | Domain session evidence, with the engine supplying recorded task events | `test_session_activity` |
| Plan an action from the round | The planner and the relevant member or task rule | `test_round_boundary` |
| Change route priority or eligibility | The dispatcher and its shared gate | `test_assistant_dispatch` |
| Change how an assistant receives a command | The [assistant adapter](assistants.md) and its transport | `test_claude_delivery` or `test_codex_queue` |
| Change a durable claim or database lookup | The relevant store module and its transaction owner | `test_loop_store` |

The round is composed in `loop.py`. The observer performs slow reads outside the write transaction. The recorder applies observations and the planner returns the actions. The dispatcher shares a route traversal and uses separate strategies for configured commands and session delivery. Both recheck the target. For a session sender, the delivery claim marks the point after which an error may mean the command already arrived. Only a missing receipt for a member `next` permits one [guarded Claude socket retry](claude-socket.md) under the same claim.

Task answers follow the same separation. `TaskAnswers` owns the transaction, `AnswerRouting` checks member eligibility, and the store binds a wake to an answer record and task run. Reading a reply cancels a pending wake. A later answer on the same task has its own identity even if the text and timestamp repeat.

Two constraints still matter for future work. The CLI and loop entry points each assemble many services. Adding a decision there ties it to startup and makes isolated tests harder. Task editing and dashboard rendering still pass long argument lists across modules. When those features change, group related state and behavior with their owner. A generic options dictionary would hide the same dependencies.

Run `test_arch` after moving responsibilities. It checks dependency direction, domain purity, database placement, the guarded tmux input path and size limits. Pair it with a behavior test showing which operation must still succeed or be refused.

## Remaining work

1. Continue separating remaining CLI and loop responsibilities while preserving existing callers and the populated migration rehearsal.
2. Monitor disk use across runs. Per-run caps leave total storage unbounded. Use [manual archival](reference.md#timed-requests) for eligible files listed by `aem job archive-list --from lead`. The command leaves the files in place.

## Verification

Run `python3 -m unittest discover tests` with tmux available. Tests use temporary teams. The dashboard suite exercises a private tmux server and pseudo-terminals, including the embedded dashboard. The timed suite covers mode changes, pauses, deadlines, log offsets, gate refusal, restart, cancellation, timeout, changed files and missing handoff records. The machine tests exercise an older writer directly against the shared schema.
