# Design of eng

## Shape
One Python program, standard library only, name `eng`. Generic: nothing about one team or product in the code. Members, machines, limits and texts are in one `team.json`. Another project needs only another folder.

| Command | Who | What it does |
|---|---|---|
| `eng run` | once, own tmux window | The loop. One round every 60 seconds |
| `eng wait` | the lead, in the background | Ends when the lead is needed and prints why, in a few lines |
| `eng report <task> <state> "<line>" --file F` | members | Sets the task, then answers with the member's next task |
| `eng next` | members | Starts the next task, shows the running one again, or says why there is none |
| `eng add`, `eng edit`, `eng answer`, `eng show` | the lead | Tasks |
| `eng mode off`, `eng mode dry` | the lead | The switch of the loop |
| `eng take <machine>`, `eng free <machine>` | members | Machines, with an end time |
| `eng status` | everybody, the owner too | One screen: members, tasks, machines. `--json` for programs |
| `eng init`, `eng config` | the lead | The team's folder, and its settings as JSON |

**Data:** SQLite, one file, in the team's folder. It is the truth. The program can write a page for reading.

## One program, many teams
- One folder per team, inside the team's own repo: `team.json`, the database, the log, the status page, the lock of the loop. Nothing lies anywhere else.
- `--dir`, then `$ENG_DIR`, then `.temp/eng-mgr` in the main checkout of the current git repo. A worktree finds the main checkout's folder. No team: `eng` says so and does nothing.
- `eng config` checks everything first and names each fault with its place. A bad file changes nothing. The loop takes new settings at its next round.
- Two teams never see or touch each other: own loop, own lock, own tasks. A second loop for one team refuses to start. The loop types only into the windows in its own `team.json`.
- `machines_db` may name a database that several teams share for machines.
- The fields: `team-json.md`.

## Rules of a task
- **After means accepted.** `--after N` waits until N is done and every second look at it too. `--look-at N` waits for the work itself.
- **A red look** brings the work back to its writer. When it is done again, the same reviewer looks again. All that waits for it stays closed.
- **Nobody looks at own work,** and who looked at a work never gets that work.
- **A task that comes back is kept for its member** and comes first at their next `eng next`: after an answer, a hold, a red look. The lead gives it to another with `--only`.
- **An answer** starts the task again at once when its member is free and its machine is too.
- **A hold on a running task** is a stop. Only the lead ends it. `eng next` and `eng report` tell the member. A report is kept, also DONE, but the task stays stopped and nothing that waits for it starts.
- **A task that is dropped or given to somebody else, and a machine that is taken by force:** its member hears it once, at the next `eng next` or `eng report`.
- **Side tasks** are named in every `eng next`, so that a cleared member knows them.
- **Machines** go with the task and are free when it is done. A question, a red and a stop keep them: something may still run there. The loop tells the lead when that lasts too long.
- **A team whose folder isn't there** keeps its machines: it may be moved, or its disk is away. `eng status` shows it, and `eng free --force` is the lead's way out.
- **Shown first, then marked.** `eng wait` marks only what it has printed. More than nine: it shows eight, and the next `eng wait` the rest. A line may come twice, but none is lost. In dry mode the lead also gets what the loop would type.
- **A dead loop** is named by `eng status`, `eng next` and `eng wait`.
- **A question is never lost.** `eng wait` reads the reports itself, also when no loop runs, and returns at once for all that the lead hasn't seen.

## One round of the loop
1. State of each member: busy, idle, waiting for an answer, dialog open, not found. Context size and cache time. Quota, where the tool shows one.
2. Simple decisions by rule:
   - A member is idle and has a task: remind it once after 2 minutes, tell the lead after 5.
   - A member is idle without a task and a task fits: the program tells it with one fixed line, "Run: eng next". No fitting task: tell the lead which kind is missing.
   - A member asks: its question goes to the lead, and it is offered another task.
   - A member's window waits, or it has no session, or it is busy and writes nothing for 25 minutes: tell the lead.
   - A task is done and needs a look: the look task is made. The writer never gets it.
   - A task's time is over, or a machine is held too long: tell the lead. NOW when another task waits for the machine.
   - A cache is about to end on an idle member: ask for the handoff, then clear.
3. What needs the lead goes on a list with one of two marks: NOW (red, question, dialog, member stuck, no work left) or LATER (done, status). NOW ends `eng wait` at once. LATER is collected and told every 30 minutes, or together with the next NOW.
4. Each item for the lead names the helper it needs: a decision (the lead), a judgement (Opus), reading (Sonnet), small steps (Haiku). The kind of task sets this, by a table in team.json.

## Typing into windows
- To Claude members it goes through the session's own message inbox if a program can use it. Find out, and say how. Otherwise typing, with all checks for a busy member, a dialog and text in the input line.
- It types only from a fixed list in the code: `/compact`, `/clear`, "Run: eng next", and a line that names a job file. Never free text. In a window everything typed looks like the owner's words, so a program must never be able to write a sentence there, above all not a yes.
- The lead may ask for `/compact` or `/clear` in its own window: `eng self compact`. It is done only when the lead is idle, its input line is empty, and for a clear a fresh handoff file exists.
- It never answers a dialog and never types into a window with text in the input line.

## Never
No approval, no judging of a red, no push, no merge, no release, no deleting. It stops nothing that it didn't start. It has an off switch, a dry mode that only says what it would do, and a log line for each act with its reason.

