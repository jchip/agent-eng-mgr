# team.json

One folder holds all of a team: `team.json`, the database, the loop's log and its lock. `eng` keeps nothing anywhere else.
It finds the folder in this order: `--dir`, `$ENG_DIR`, then `.temp/eng-mgr` in the main checkout of the git repo you are in. All worktrees of a repo share that one.

Start from `team.example.json`. `eng init` makes the folder, with a `.gitignore` that keeps it out of git. `eng config FILE` checks the whole file, names each fault with its place, and takes it only when there is none. `eng config -` reads it from stdin, `eng config` prints the settings in use. After the first time, only the lead can change them.

| Field | Needed | What it is |
|---|---|---|
| `meta.project` | yes | The project's name |
| `meta.lead` | yes | Names that may add tasks, edit them and change the settings |
| `meta.repo` | no | The repo, for people who read the file |
| `meta.lead_panes.<name>` | no | The tmux pane of a lead, so that the lead's commands need no `--from` |
| `levels` | yes | How hard a task can be, easy ones first |
| `kinds.<name>.level` | yes | The level of a task of this kind, when the lead gives none |
| `kinds.<name>.helper` | yes | Who judges its result: the lead or a model. `eng wait` names it |
| `kinds.look` | yes | `eng` makes second looks of this kind |
| `members.<name>.group` | yes | A group name. `--only` and `--never` take members and groups |
| `members.<name>.levels` | yes | The levels this member can do |
| `members.<name>.pane` | no | Its tmux pane. `eng` knows by it who is asking |
| `members.<name>.first` | no | true: when others could do a task too, they leave it to this member |
| `members.<name>.out` | no | Why this member gets nothing now, for example an empty quota. The loop leaves it alone |
| `members.<name>.state` | no | For a tool other than Claude Code: a command as a list. It prints `STATE CONTEXT-TOKENS QUOTA-LEFT-IN-PERCENT`, for example `idle 120000 45.5`. States: idle, busy, waiting, gone. `?` is unknown |
| `members.<name>.context` | no | Tokens. Above it, an idle member is to be cleared before its next task |
| `machines.<name>.group` | no | Machines that share a limit |
| `limits.running_at_most.<priority>` | no | Tasks of this priority at once |
| `limits.machine_groups.<group>` | no | Machines of this group in use at once |
| `machines_db` | no | A database that several teams share for `take` and `free`, seen from the team's folder. All of them must use the same machine names. Each team's own limits count the machines of all |

New settings can't drop anything that open work needs: a member with a running task, a name in `--only` or `--never`, a machine, a kind, a level. `machines_db` can't change while a machine is in use.
The loop takes new settings at its next round.

A Claude Code member needs only its `pane`. The loop reads the session's own files: its state, the size of its context, the end of its cache. A member without `pane` and `state` is not watched.
