# Design of AEM

## Shape
Central AEM and the standalone remote adapter are independently runnable Python applications. They share the `aem` CLI and the remote protocol. AEM owns scheduling and team state and embeds a local adapter. Each remote adapter owns its local sessions, journal and dashboard. The optional gateway accepts connections for one team. Each team keeps its members, machines, limits and texts in its own `team.json`.

| Command | Who | What it does |
|---|---|---|
| `aem run` | once per team | Runs the scheduler and embedded local adapter. The default interval is 15 seconds. A terminal also shows the dashboard |
| `aem remote-gateway CONFIG` | central machine | Offers [HTTPS discovery and administration](remote-gateway.md) and an optional gRPC listener for the team |
| `aem remote-connect HOME` | once per remote adapter | Runs the [standalone adapter](remote-members.md) with its dashboard and connects to AEM over gRPC or SSH |
| `aem remote-dash HOME` | remote machine | Optional read-only viewer of the adapter dashboard |
| `aem dash` | everybody | The dashboard alone. A program of its own that copies the data into memory and only reads, so it can't slow or stop a loop. Its faults go to `loop.log` when it runs beside a loop |
| `aem notices` | the lead | Prints what waits for the lead, marks it as read and ends at once. The loop types this command into the lead's pane |
| `aem wait` | the lead, in the background | Ends when the lead is needed and prints why, in a few lines |
| `aem report <task> <state> "<line>" --file F` | members | Sets the task, then answers with the member's next task |
| `aem next` | members | Starts the next task, shows the running one again, or says why there is none |
| `aem schedule`, `aem monitor`, `aem job` | members and leads | [Timed requests](reference.md#timed-requests) for messages, log matches and gated commands. The dashboard shows active requests under Timers |
| `aem add`, `aem edit`, `aem answer`, `aem show` | the lead | Tasks |
| `aem mode live`, `dry`, `off` | the lead | The switch of the loop. Live types, dry only says what it would type |
| `aem out <member> ["why"]` | the lead | The quick stop for one member. Without the why it is back |
| `aem idle-ok <member> --until HH:MM "why"` | the lead | Marks one member idle on purpose (at most 45 min). `--off` ends it |
| `aem hold-machine <machine> "why" --until HH:MM` | the lead | Holds a machine for the lead until HH:MM (no tasks, no notices). `--off` releases it |
| `aem save --file F` | members | The handoff, before a clear |
| `aem team plan`, `apply`, `back` | the lead | New names, windows and members |
| `aem team reshuffle` | the lead | The team's windows first, in one [order](reshuffle.md) |
| `aem team set --count N --model M` | the lead | Another size or model for a managed team. See [resize](resize.md) |
| `aem take <machine>`, `aem free <machine>` | members | Machines, with an end time |
| `aem status` | everybody, the owner too | One screen: members, tasks, machines. `--json` for programs |
| `aem init`, `aem config` | the lead | The team's folder, and its settings as JSON |

**Data:** SQLite, one file, in the team's folder. It is the truth. The program can write a page for reading.

## Team and adapter state
- Each team's folder holds `team.json`, the database, the log, the status page and the loop lock.
- Each standalone adapter keeps its settings and journal in its own directory on the remote machine. It needs no copy of the team database. The gateway stores its credentials separately.
- `--dir`, then `$ENG_DIR`, then `.temp/eng-mgr` in the main checkout of the current git repo. A worktree finds the main checkout's folder. No team: AEM says so and does nothing.
- `aem config` checks everything first and names each fault with its place. A bad file changes nothing. The loop takes new settings at its next round.
- Two teams never see or touch each other: own loop, own lock, own tasks. A second loop for one team refuses to start, and a loop ends when its lock was replaced. The loop types only into the windows in its own `team.json`.
- `machines_db` may name a database that several teams share for machines.
- The fields: `team-json.md`.

## Rules of a task
- **After means accepted.** `--after N` waits until N is done and every second look at it too. `--look-at N` waits for the work itself.
- **A look reports GO or NOGO, not DONE.** `NOGO` (or `RED`) brings the work back to its writer and frees the reviewer at once. When the work is done again, the same reviewer looks again. All that waits for the look or its work stays closed.
- **Nobody looks at own work,** and who looked at a work never gets that work.
- **A task that comes back is kept for its member** and comes first at their next `aem next`: after an answer, a hold, a red look. The lead gives it to another with `--only`.
- **An answer** starts the task again at once when its member is free and its machine is too.
- **A hold on a running task** asks the member to stop safely. The loop sends `aem stop` at an idle prompt. Once stopped and finished with the machines, the member confirms with `aem later N now --file STATE`. This frees the member and the task's machines. The task stays held, even after a DONE report, until the lead uses `aem edit N --state READY`. The original member gets it back first with the saved file unless the lead reassigns it.
- **A task that is dropped or given to somebody else, and a machine that is taken by force:** its member hears it once, at the next `aem next` or `aem report`.
- **Side tasks** are named in every `aem next`, so that a cleared member knows them.
- **Machines** go with the task and are free when it is done. A question, a red and a stop keep them: something may still run there. The loop tells the lead when that lasts too long. `RED --keep` tells the lead at once while keeping the task running until the member reports again or runs `free`.
- **A team whose folder isn't there** keeps its machines: it may be moved, or its disk is away. `aem status` shows it, and `aem free --force` is the lead's way out.
- **Shown first, then marked.** `aem wait` marks only what it has printed. More than nine: it shows eight, and the next `aem wait` the rest. A line may come twice, but none is lost. Red and questions come before what the loop would type. A new `aem wait` takes over, and the old one ends without marking anything. In dry mode the lead also gets what the loop would type.
- **Open decisions.** `aem notices` starts with every task in the dashboard’s NEEDS THE LEAD list under STILL OPEN. Each row gives the task, member, report, age and command to close it. Replace `<answer>` with the decision. JSON includes these rows first with the mark `STILL OPEN`. The board counts each display once, even when a check-in also includes the report. Answering, editing, holding or dropping the task clears the decision. A newer report replaces it. Answers and closing edits list any open dependent tasks, continuations and active log watch, or say `nothing follows`. Open decisions ride along with ordinary notices. When otherwise quiet the lead gets the same fixed request every `limits.open_again_minutes` (default 30).
- **The loop wakes the lead.** When something waits and no `aem wait` runs, the loop types `Run: ... eng.py notices` into the pane in `meta.lead_panes`. The screen decides if it may type: the input line must be empty and no dialog open. The session's own status counts only when it is gone or shows a dialog, because a lead with background tasks looks busy for hours. Unread after 5 minutes: it types again, then every 10 minutes. The dashboard shows red after 3 unread tries, after 10 minutes in which it could not type (with the reason), and when the pane is gone.
- **A free member without fitting work** wakes the lead, also while others have READY tasks. See [what wakes the lead](reference.md#what-wakes-the-lead).
- **A dead loop** is named by `aem status`, `aem next` and `aem wait`.
- **A question is never lost.** `aem wait` reads the reports itself, also when no loop runs, and returns at once for all that the lead hasn't seen.

## One round of the loop
1. State of each member: busy, idle, waiting for an answer, dialog open, not found. Context size and cache time. Quota, where the tool shows one.
2. Simple decisions by rule:
   - A member is idle and has a task (no background command, no `until`, no open QUESTION): remind it once with `next` after 2 minutes, tell the lead after 5. One line for each task and member: the next time it tells the lead instead. Only a clear or an answer makes it new.
   - A member with a stopped task, with a question or a red that has no answer, or with a command of its own still running gets nothing typed. The lead hears why.
   - A member is idle without a task and a task fits: the program tells it with one fixed line, "Run: ... eng.py next". No fitting task: clear context while cached and include free members on one summary line. Wake the lead once after `limits.free_wait_minutes` (not during `limits.quiet`), and again only when it has a new option for that member. It also wakes when a free member only lacks a lead decision (unheld WAITS/RED or unblocked P1 task whose eligible members are busy over 20 minutes).
   - A member asks: `"WAIT HH:MM ..."` sets `not-before` itself and goes to the summary; any other question wakes the lead at once, and the member is offered another task.
   - A check-reported busy machine goes to the summary once per machine per busy episode, and wakes the lead at once if a P1 task is stuck on it for 10 minutes.
   - A timed task blocked by a machine (held by another task, held by the lead, or busy) wakes the lead at once starting 5 minutes before its start time, naming the machine and its holder.
   - A `NO GO` sends the work back to its author and reopens the look for the same reviewer. Outside automatic review chains every NOGO is urgent. Within a chain, intermediate NOGO reports stay quiet unless the task or report has `--escalate`. Questions, RED failures, chain completion and the round limit are urgent.
   - A member's window waits, or it has no session, or it is busy and writes nothing for 25 minutes: tell the lead.
   - A task is done and needs a look: the look task is made. The writer never gets it.
   - A task's time is over, or a machine is held too long: tell the lead. NOW when another task waits for the machine.
   - A free member at its group's idle threshold (default 50k) keeps a warm context until the final 10 minutes before cache expiry. With no deadline, ordinary cleanup waits 10 idle minutes. A pending follow-up or review waits for a known deadline and requires a save. A fresh report can otherwise serve as the handoff if there was no later work. Only the member chosen for unrelated work prepares its context at handoff. Fresh sessions skip cleanup. `idle-ok` affects notices only.
   - The computer slept or its clock was set: the time before doesn't count as silence. `aem wait` measures with a clock that nobody sets.
3. What needs the lead goes on a list with one of two marks: NOW (red, question, dialog, member stuck, urgent NO GO, chain completion or limit, timed machine block, P1 stuck on busy machine, free member without fitting work) or LATER (done, WAIT, engine restart or gap, busy machine summary, status). NOW ends `aem wait`. Wakes within 90 seconds are joined. LATER is sent in a summary after `limits.lead_summary_minutes` (default 30) if something changed, or together with the next NOW.
4. Each item for the lead names the helper it needs: a decision (the lead), a judgement (Opus), reading (Sonnet), small steps (Haiku). The kind of task sets this, by a table in team.json.

## Typing into windows
- **Fixed input.** `FixedLine` builds `/clear`, `/compact`, `/rename <name>` and fixed invocations of `next`, `save`, `stop`, `later`, `end-wait` and lead `notices`. It validates IDs, names and paths. Only `InputLineGuard` sends tmux keys. Typed text looks like the owner's words, so it never includes task or report text, scripts or arbitrary instructions.
- The command is whole, with paths and the member's id, because a cleared session doesn't know what AEM is.
- **Whose window:** the session's program must be a child of the pane's first program, on the team's own tmux server (`meta.tmux`). Pane numbers of two servers can be the same. `$TMUX` doesn't count. The pane is looked up each round by the session's name or by `ENG_MEMBER` (`team-json.md`). Two claims or none: nothing is typed, and the lead hears why. For a member that is found only by the number in `team.json`, AEM keeps the tmux server's pid and start time: if tmux restarts, it types nothing to that member until the lead confirms the panes with `aem config` or `aem team apply`. It also refuses a pane whose session is named after another member.
- **Before typing** it looks again: still idle, the same session, no act since. The input line must be there and empty. A grey hint is empty. A dialog, a scrolled window or a text of somebody: nothing is typed, and the lead hears it after 5 minutes.
- **Enter comes only when exactly the typed line stands there.** If somebody typed at the same moment, all of it stays there for them to see. Right before Enter, AEM commits the typed mark (and for `/clear`, uses up the saved handoff and stores the handoff note) to the database, so a crash or full disk afterwards never repeats the line or loses the note.
- It types while it holds the database's lock and reads the switch and the settings under it. So nothing comes after `aem mode dry` or `aem out` has answered.
- Typed, and nothing came of it for 5 minutes: the lead hears it.
- Only Claude Code gets typed lines. For a member with a `state` command the lead hears what it should get.

## New names and members
- **A member is not its name.** Its key in `team.json` is a fixed id. Tasks, reports, stops and messages hang on the id. A new name moves nothing.
- **An old name stays known.** A name belongs to the member who has it today. If nobody has it, it leads to the member who had it. The pane that a command comes from decides first, because a session can still use an old name. If several members of today had the name and no pane helps, AEM asks: it doesn't guess. Removed members never count.
- `aem team plan FILE` says what would change. `aem team apply FILE` does it, or refuses with every reason and changes nothing. `aem config` can't change names or windows.
- **Windows** move by their ids, first to free numbers. The window that somebody looks at stays selected. A number that another window has is refused.
- **`/rename`** is typed by a live loop, with all the checks above. The session's own file says which name it has. Until that is the new one, `aem status` shows both, and AEM knows the session by its pid: in a swap it still has the other member's name.
- **Each member hears** its new name and the lead's once, with its next `aem next` or `aem report`.
- **A member that leaves:** its open tasks go to READY for anybody, or to the member that `hands` names. A stop stays a stop. While it holds a machine, the plan is refused. Its session stays open.
- `aem team back` brings the team before the last apply. Who is out stays out. Tasks that were handed on stay where they are.

## Never
No approval, no judging of a red, no push, no merge, no release, no deleting. It stops nothing that it didn't start. It has an off switch, a dry mode that only says what it would do, and a log line for each act with its reason.

