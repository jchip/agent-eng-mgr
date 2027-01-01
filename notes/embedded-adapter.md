# Local adapters and the central team

The engine starts one private adapter thread under the existing team lock. Its request loop handles named probes, round observation, and typed actions. The continuous scheduler captures the round inputs, submits at most one observation at a time, and waits for its result or the next deadline. Ticks during an observation coalesce into one follow-up round. The scheduler rechecks the inputs before storing decisions and delivering actions. A direct single round takes the same lock and returns after observation and apply.

The supervisor still detects a stuck round from the absence of round progress. On stop, the adapter closes admission, cancels any running member state command or project check it started, and waits up to one second for the in-flight observation. Only the scheduler can apply a result, so an observation that outlives shutdown cannot store a decision or deliver an action.

## Monitor log reads

In the continuous engine, a due log monitor is read on its own daemon thread, not on the adapter thread. There is one read per monitor, at most 8 in all and 4 for one log folder. A finished read wakes the scheduler. The scheduler alone takes the write lock, claims the run and saves the cursor. It applies a read only if the monitor's due time and settings are still those that were read. A stop or restart drops unsaved reads, and they are read again. A finite `--rounds` run still reads inline.

A read that never returns is not stopped and raises no notice. It holds one slot until the engine ends. Four such reads in one folder hold back the other monitors of that folder. Eight hold back all log monitors. Schedules, jobs and rounds go on.

The team database holds the stable embedded adapter ID and a new generation for each engine. The dashboard reads the `embedded` status alongside the separate `remote` mapping. A remote connector named `embedded` cannot take the local entry. The public snapshot gives the ID, generation, start and last update times, connection state and member summaries. It excludes process IDs, terminal targets, pins, session identifiers and delivery tokens. A stopped or stale worker advertises no actions. Reading status never starts a worker or launches an assistant.

The worker runs placement and observation probes through the existing assistant and terminal adapters. The version 2 status fields carry state, session identity and available metrics. The local result also preserves native pins, hook evidence, context and other fields needed by existing policy. Local identity stays local. The SSH connector exposes only its journal-scoped session mark. Remote readings still come from the central store. Both appear in the same team status and dashboard. The optional [remote dashboard](remote-members.md) shows only that connector's host.

The only local action on this channel is a member inbox wake. AEM commits the sending claim for the unread token before dispatch. The worker accepts a typed inbox action for that member and session, reconstructs the fixed line from local paths and uses the existing guarded sender. The central readiness check covers live mode, membership, pin, current session, token and claim. The adapter checks again before input. The common driver result distinguishes delivery, proven refusal and uncertainty. A lost reply leaves the token uncertain. SSH retains its durable journal, sequence fence and query recovery.

## Restart and delivery

The next engine reconciles local inbox claims under the team lock before the first round. Each claim carries a durable action ID and generation. Observations, input authorization and completion reject a replaced generation. The adapter rediscovers existing members through the usual placement and ownership checks. Starting this service performs no launch, rename, restart or task assignment.

| Last durable state | Recovery |
| --- | --- |
| Queued | No input was authorized. Reuse the ID only after checking the same unread token, terminal server, pane, session and pin against fresh evidence. |
| Armed | AEM committed permission immediately before the guarded Enter, socket send or configured sender call. The operation might have succeeded. Mark uncertain and suppress replay for that token even if the old process ID was reused. |
| Sent or uncertain | Suppress repeat delivery for the same token. |
| Proven refusal | Apply the normal inbox retry delay. |

The authorization check runs through a narrow central guard. In the continuous engine the scheduler commits the authorization and the delivery worker performs the input. A crash between authorization and actual input can leave an unsent wake uncertain. The durable claim prevents a second Enter.

The continuous scheduler waits for deadlines and named completion sources. A bounded delivery pool handles independent members. Admission reserves the member, the terminal target and any task in the delivery plan. Workers request the scheduler's decision before the effect and return the result for settlement. Ordinary commands, guarded pane input, lead notices and inbox wakes retain their existing checks. Automatic process relaunch still uses its lifecycle claim.

The worker is trusted code in the same process. Only built-in wiring supplies probes and guards. Incoming messages cannot select a callable, executable, terminal address or command text.

## Lifecycle migration

The following capabilities are future work. Neither transport grants them through an inbox or next binding. Keep authorization, desired membership, work ownership, configuration and audit records central. Require an explicit operation grant for the member and host, a current team revision and a matching adapter capability. The adapter owns process discovery, hooks and terminal operations. Reject stale or conflicting evidence. Persist intent before mutation and reconcile uncertain results by operation ID before allowing another attempt.

| Capability | Central decision | Adapter work and acceptance check |
| --- | --- | --- |
| Detect | Scope discovery to configured members and the selected endpoint. Detection grants no control. | Move the probes in member placement and startup adoption behind one inventory operation. Return opaque identity and ownership evidence. Duplicate claims and replaced servers must fail closed. |
| Add | Keep team add preview, lead approval, roster validation and final write in AEM. | Extract launch and registration from team_add. Start only a supported profile and return an ownership receipt. Retrying after a lost reply must find the same child. |
| Remove | Keep team_resize work and reservation checks. Require explicit removal and recheck membership before detaching. | Separate detachment from stopping. Stop only a proven AEM-owned instance. A reused pane or adopted process must survive. |
| Rename | Check name uniqueness, old identity and approved team change centrally. | Route the fixed rename and window label through the selected adapter. Verify the same session under the new name before retiring the old pin. Refuse arbitrary text. |
| Restart | Require an authorized restart and valid handoff or recovery state. | Move restart_owned and integration restart execution behind a pinned operation. Recheck ownership and process birth before stopping. Confirm a new identity before dispatch resumes. Test lost receipts at both stop and launch. |
