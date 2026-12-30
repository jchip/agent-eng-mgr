# Runtime state in database version 7

The first write transaction upgrades the team database. It takes the existing locks on the team and shared machine files, creates the typed tables, copies the state and reads it back. A missing key or changed value aborts the transaction. Only after verification does the writer drop the old `loop` table and set the version to 7. A failed transaction leaves version 6 intact. The dashboard can read a version 6 team by converting an in-memory copy.

## Inventory

The executable inventory in [store/state.py](../eng/store/state.py) declares the columns and types. It covers 51 runtime keys and the historical `lead_woke` key. Each collection has its own table. A presence flag in `engine_state` distinguishes an empty collection from an absent one. Positions preserve list order, duplicates and map iteration order. Map identifiers remain text, including decimal task keys. Expired markers and historical entries can exist without a current member, machine or task.

| Version 6 keys | Version 7 storage |
| --- | --- |
| `folder`, `mode`, `awake`, `beat`, `shuffled`, `waiter`, `checkin_seq`, `checkin_skip`, `wait_sample_at`, `lead_woke` | Individual columns on the single `engine_state` row |
| `tmux`, `waiter_live`, `lead_wake`, `lead_context` | `server_pin`, `lead_waiter`, `lead_wake`, `lead_context`. Includes server identity, waiter heartbeat, blocked wake reason and pane observations |
| `states` | `member_runtime` with usage, `context_unknown`, model, session, status, cache, turn and timer fields |
| `claude_models`, `claude_model_epochs` | `member_claude_model` with configuration and identity lists and a model name, and `member_claude_model_epoch` with an integer generation per member |
| `pins`, `heard`, `had_env`, `warned_free_ok` | `member_pin`, `member_heard`, `member_env`, `warned_free_ok` |
| `busy_after_idle`, `end_wait_busy`, `rest_from`, `free_told`, `wait_hist` | `member_busy_after_idle`, `member_end_wait_busy`, `member_rest`, `member_free_told`, `member_wait_history` |
| `idle_ok`, `idle_ok_expired`, `out_clear`, `out_keep` | `member_idle_ok`, `expired_idle`, `member_out_clear`, `member_out_keep` |
| `saved`, `deferred`, `reservations`, `task_quiet` | `member_handoff`, `task_deferral`, `task_reservation`, `task_quiet` |
| `hold_stops`, `timed_wakes`, `clear_contexts` | `task_hold_stop`, `member_timed_wake`, `member_clear_context`. A claimed timed wake keeps its member row with a null value until it is removed |
| `escalate_tasks`, `escalated_reports` | `task_escalation`, `report_escalation` |
| `machine_holds`, `machine_holds_expired`, `p1_busy_since`, `bottle` | `machine_hold`, `expired_machine_hold`, `p1_machine_wait` with the original task and machine key, `task_bottleneck` |
| `batch`, `seen`, `checkin_last`, `checkin_waited` | `checkin_batch`, `notice_seen`, `checkin_state`, `checkin_waited`. No timestamp is invented for old seen keys |
| `jam_log_queue`, `jam_log_waits` | `jam_queue`, `jam_wait` |
| `checks` | `project_check` with per-check run times, sequence, busy state, deduplication and history |
| `machine_plugins` | `machine_plugin_runtime` with configuration, observations, run history and success or error fields per plugin |
| `untils` | `log_wait` with request ID, member, task, request and end times, file, matches, byte offset, anchor, deadline and result |

Variable-length nested fields such as match patterns and check history use JSON in named columns. Row extensions retain explicit nulls, unexpected field types and unknown fields. Unknown keys, invalid JSON and incompatible legacy shapes survive in `state_extension`. The compatibility function `loop.value` reads and replaces one logical value through the store. No second copy of current state is maintained. Rollback preserves JSON values, without guaranteeing identical whitespace or object field order.

An earlier version 7 layout can still read newly declared keys from its extensions. The writer creates the missing collection on its first write for that key and adds `context_unknown` on the first `states` write. Offline rollback prepares missing tables in its disposable copy. The read-only dashboard and event queue leave the source unchanged. The event queue reads mode, machine holds, and check expiry from either version within a single snapshot, including before the first version 6 write upgrade.

Tasks, relationships, work credit, reports, messages, notices including typed and told timestamps, logs and names keep their original rows. The same applies to seniority and pending return owners in `task_assignment`. When the v6 source predates seniority, the writer creates an empty assignment table. The dashboard prepares that table in memory. The existing optional `timed` and `job_run` tables and indexes stay in place, including active runs and tokens. The separate machine database keeps the five-column task lease format, job leases and mutual exclusion triggers used by older writers. Supervisor ownership and recovery progress use the process and lock file. Recovery notices remain in the existing notice table. Event deadlines are rebuilt from persisted state.

## Rehearsal and offline rollback

Run `python3 -B -m unittest discover -s tests -p test_state_v7.py` at the repository root. The fixture builds a synthetic version 6 team with both lease types, task seniority, and pending returns. It compares all original tables after upgrade and verifies the restored rows and runtime values, including the original assignment rows. A separate case rehearses the upgrade and rollback from a version 6 source without `task_assignment` and checks that the new table is empty. The tests also cover rollback after new version 7 writes.

1. Quiesce all writers and hosted jobs before taking a consistent offline backup. Keep the team database, shared machine database, configuration, logs and referenced state files together. Include any SQLite sidecars or take a SQLite backup. Keep the original backup untouched.
2. Use a separate offline copy of the version 7 team database. From the repository root run the following with a new destination path.

   ```sh
   (cd eng && python3 -B -m store.rollback /offline/copy/eng.db /offline/rehearsal/restored.db)
   ```

3. The tool opens the input read-only, backs it up to a temporary file, checks integrity and foreign keys, reconstructs the version 6 table in an exclusive transaction and checks again. It publishes the result only if the destination does not exist. It never opens the machine database or starts a loop.
4. Verify `PRAGMA user_version` returns 6, `PRAGMA integrity_check` returns `ok` and `PRAGMA foreign_key_check` returns no rows. Compare outstanding work, jobs, notices and both lease types against the offline backup. Keep the same team folder identity when returning to service, since machine leases contain that identity. Use a version 6 client for the restored copy. A version 7 writer upgrades it again. Never point a rehearsal at shared production leases or start a second loop against the same work.
