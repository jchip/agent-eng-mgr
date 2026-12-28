# team.json

One folder holds all of a team: `team.json`, the database, later the log, the status page and the lock of the loop. `eng` keeps nothing anywhere else.
It finds the folder in this order: `--dir`, `$ENG_DIR`, then `.temp/eng-mgr` in the main checkout of the git repo you are in. All worktrees of a repo share that one.

Start from `team.example.json`. `eng init` makes the folder, with a `.gitignore` that keeps it out of git. `eng config FILE` checks the whole file, names each fault with its place, and takes it only when there is none. `eng config -` reads it from stdin, `eng config` prints the settings in use. After the first time, only the lead can change them.

| Field | Needed | What it is |
|---|---|---|
| `meta.project` | yes | The project's name |
| `meta.lead` | yes | Names that may add tasks, edit them and change the settings |
| `meta.repo` | no | The repo, for reading only |
| `levels` | yes | How hard a task can be, easy ones first |
| `kinds.<name>.level` | yes | The level of a task of this kind, when the lead gives none |
| `kinds.<name>.helper` | yes | Who judges its result: the lead or a model. `eng wait` will name it |
| `kinds.look` | yes | `eng` makes second looks of this kind |
| `members.<name>.group` | yes | A group name. `--only` and `--never` take members and groups |
| `members.<name>.levels` | yes | The levels this member can do |
| `members.<name>.pane` | no | Its tmux pane. `eng` knows by it who is asking |
| `members.<name>.first` | no | true: when others could do a task too, they leave it to this member |
| `machines.<name>.group` | no | Machines that share a limit |
| `limits.running_at_most.<priority>` | no | Tasks of this priority at once |
| `limits.machine_groups.<group>` | no | Machines of this group in use at once |
| `machines_db` | no | A database that several teams share for `take` and `free`, seen from the team's folder. All of them must use the same machine names. Each team's own limits count the machines of all |

New settings can't drop a member with a running task, or a machine, kind or level that an open task needs.
