# agent-eng-mgr

`eng` runs the mechanical work of a team of AI coding agents: tasks, hand-outs, machines, idle members, contexts.
A lead (a person or an agent) decides. `eng` never approves, judges, pushes or deletes.

- Python 3.9 or newer, standard library only. Apple's `/usr/bin/python3` is enough.
- Many teams: each has one folder in its own repo, with its `team.json` and its SQLite database. Teams never see each other, but they can share machines.
- One loop per team, one round a minute (not built yet).

## Use
```
cd ~/my-project
alias eng="python3 ~/agent-eng-mgr/eng/eng.py"
eng init                                      # makes .temp/eng-mgr in the main checkout
eng config my-team.json                       # start from team.example.json
eng add "Repair the parser" --kind code --needs-look --from lead
eng next --from ada
eng report 1 DONE "repaired, 12 tests green" --file report.md --from ada
eng status
```
`eng --help` lists all commands. The settings: `notes/team-json.md`.

Tests: `python3 -m unittest discover tests`, and the same with `/usr/bin/python3`.

Status: being built. See `notes/README.md`.
