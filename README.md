# agent-eng-mgr

`eng` runs the mechanical work of a team of AI coding agents: tasks, hand-outs, machines, idle members, contexts.
A lead (a person or an agent) decides. `eng` never approves, judges, pushes or deletes.

- Python 3.9 or newer, standard library only. Apple's `/usr/bin/python3` is enough.
- Many teams: each has one folder in its own repo, with its `team.json` and its SQLite database. Teams never see each other, but they can share machines.
- One loop per team, one round a minute.

## Use
```
cd ~/my-project
alias eng="python3 ~/agent-eng-mgr/eng/eng.py"
eng init                                      # makes .temp/eng-mgr in the main checkout
eng config my-team.json                       # start from team.example.json
eng run                                       # the loop, in a window of its own. Dry: it only writes what it would do
eng mode live --from lead                     # now it types into the members' windows. The way back: eng mode dry

eng add "Repair the parser" --kind code --needs-look --from lead
eng next --from ada                           # starts the task
eng report 1 QUESTION "Keep the old format?" --from ada
eng answer 1 "Yes, for one release" --from lead
eng report 1 DONE "repaired, 12 tests green" --file report.md --from ada
eng wait --from lead                          # ends when the lead is needed
```
`eng --help` lists all commands. `--from` is only needed when the tmux pane isn't in `team.json`.
- The settings: `notes/team-json.md`. What the rules are, and why: `notes/design.md`.
- Tests: `python3 -m unittest discover tests`, and the same with `/usr/bin/python3`.

Status: being built. All commands are there, also typing into tmux windows. No real team runs on it yet.
