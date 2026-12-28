# Design of eng

## Shape
One Python program, standard library only, name `eng`. Generic: nothing about one team or product in the code. Members, machines, limits and texts are in one `team.json`. Another project needs only another folder.

| Command | Who | What it does |
|---|---|---|
| `eng run` | once, own tmux window | The loop. One round every 60 seconds |
| `eng wait` | the lead, in the background | Ends when the lead is needed and prints why, in a few lines |
| `eng report <task> <state> "<line>" --file F` | members | Sets the task, then answers with the member's next task |
| `eng next` | members | Next task, or the reason why there is none |
| `eng add`, `eng edit`, `eng show` | the lead | Tasks |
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

## One round of the loop
1. State of each member: busy, idle, waiting for an answer, dialog open, not found. Context size and cache time. Quota, where the tool shows one.
2. Simple decisions by rule:
   - A member is idle and has a task: remind it once after 2 minutes, tell the lead after 5.
   - A member is idle without a task and a task fits: the program tells it with one fixed line, "Run: eng next". No fitting task: tell the lead which kind is missing.
   - A member waits for an answer: its question goes to the lead, and it is offered another task.
   - A task is done and needs a look: the look task is made. The writer never gets it.
   - A task's time is over, or a machine's time is over: tell the lead.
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

