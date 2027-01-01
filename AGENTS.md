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
- Act on new or changed tickets in the same turn. Check the latest requirements, prioritize the work, and add or update the corresponding AEM tasks. Include ticket IDs and acceptance checks, record real dependencies, and let AEM assign the team. Surface blockers promptly.
- Follow member reports through review and independent verification. With the owner's authorization, commit and push each verified fix and close its ticket after confirming delivery. Recheck the open list before finishing.

## Working as an AEM member

These instructions apply to a configured member receiving a fixed command from this repository's team. The lead assigns work through `eng`.

- On `Run: ... eng.py next ...`, run the command, read any handoff it names, and carry out the assigned work in this turn. Verify the result and report it with the command shown by `eng`. Follow any next assignment it returns. If nothing is ready, end the turn.
- On `Run: ... eng.py save ...`, follow the command's instructions. Record the task, progress, decisions, remaining steps, running work and waits in the handoff. Register the file with `eng save` and end the turn.
- Keep the same permissions and project rules after a reset. Report a QUESTION to the lead if an assignment needs a decision or more access.

An opted-in lead may receive fixed `Run: ... eng.py lead-save ...` and
`Run: ... eng.py lead-restore ...` commands. Verify the command and team. Follow
the save instructions, register the handoff, and end the turn. On restore,
read the handoff and reconcile notices and open tickets before resuming work.
