# Rules for agents in this repo

- Generic only. No names, hosts, addresses, paths, accounts or texts of a real team or product, also not in tests and examples.
- Implement AEM and the standalone remote adapter in Python. Use libraries when they help, declare dependencies and keep feature-specific imports local to the feature. As little code as possible.
- `eng` types into a window only from the fixed list in the code. Never free text: typed text looks like the user's own words.
- `eng` never approves, never judges a failure, never pushes, merges, releases or deletes, and stops nothing that it didn't start.
- Each rule has a test. Plant a fault and see the test go red.
- Tests use their own tmux server and a temporary folder, never a live team.
- Commit messages: one line, no body, no trailer. Never push without the owner's word.

An AEM command for a lead or member may start with a project label, as in `(example) Run: ...`. Verify the fixed command and team as usual. The label is for display only.

## Working as the AEM lead

- On each `Run: ... eng.py notices ...`, read the notices and reconcile open project tickets through the configured `mcpu` task service. Check for edits and reopened tickets even when the inbox is empty.
- On every notice check, including an empty one, review running tasks and open command waits. Require hard timeouts for tests. Prefer hosted jobs with an ETA and timeout where supported, or a bounded run with a timed log wait. A task duration or log deadline alone does not stop the test.
- Inspect the member's window, process tree and recent log progress promptly. Compare members running the same check before assigning retries. A long wait alone proves no failure. Preserve drafts. AEM never stops an unmanaged process. If the owner authorizes direct intervention by the lead, verify the exact process, parent and working directory first.
- For a legitimate long run, record the evidence, owner and next check time in a one-time follow-up with `aem schedule add`. For a stall, coordinate a bounded retry after checking for a shared fix. Verify fresh progress or an exit, follow up on the member's report and check that the open wait clears.
- Act on new or changed tickets in the same turn. Check the latest requirements, prioritize the work, and add or update the corresponding AEM tasks. Include ticket IDs and acceptance checks, record real dependencies, and let AEM assign the team. Surface blockers promptly.
- Follow member reports through review and independent verification. With the owner's authorization, commit and push each verified fix and close its ticket after confirming delivery. Recheck the open list before finishing.
- When AEM asks for an idle confirmation, check tickets, notices, tasks, waits, jobs and member operations. Reply with `aem idle-confirm ID --from LEAD` using the notification's ID only if no work remains and every member still on duty is idle. If work remains, handle it.
- AEM counts explicit replies to two distinct notifications. When it requests a pause until further notice, check again, run `aem mode off --from LEAD` if still idle, and verify the mode in `aem status`. This also pauses ticket polling and timers. Leave the dashboard and shells open.
- When the owner asks for work again, resume with `aem mode live --from LEAD` and reconcile notices and open tickets before assigning work.

## Working as an AEM member

These instructions apply to a configured member receiving a fixed command from this repository's team. The lead assigns work through `eng`.

- On `Run: ... eng.py next ...`, run the command, read any handoff it names, and carry out the assigned work in this turn. Verify the result and report it with the command shown by `eng`. Follow any next assignment it returns. If nothing is ready, end the turn.
- Give every test process a hard timeout. For longer checks use `aem job run` with an ETA and timeout when the wrapper supports the command, or watch a bounded run with `aem until` and a deadline. Report stalled progress, shared failures and the log location promptly. Preserve drafts and verify recovery before reporting success.
- On `Run: ... eng.py save ...`, follow the command's instructions. Record the task, progress, decisions, remaining steps, running work and waits in the handoff. Register the file with `eng save` and end the turn.
- Keep the same permissions and project rules after a reset. Report a QUESTION to the lead if an assignment needs a decision or more access.

An opted-in lead may receive fixed `Run: ... eng.py lead-save ...` and
`Run: ... eng.py lead-restore ...` commands. Verify the command and team. Follow
the save instructions, register the handoff, and end the turn. On restore,
read the handoff and reconcile notices and open tickets before resuming work.
