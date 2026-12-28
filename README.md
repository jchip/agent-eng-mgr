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
eng free 1 "Need another machine" --from ada  # hands the task back: READY again, never for ada
eng report 1 DONE "repaired, 12 tests green" --file report.md --from ada
eng wait --from lead                          # ends on a consolidated check-in (interrupts on QUESTION, dialog, stuck, P1 RED)
eng status --last 5                           # prints the last 5 minutes from rounds.log
```
`eng --help` lists all commands. `--from` is only needed when the tmux pane isn't in `team.json`.

## Tell the members
Put this into the instructions that your agents read at their start (`CLAUDE.md` or the like). Without it a careful agent runs `eng next`, reads its task and asks whether it may do it.
```
The program eng hands out the tasks of this team's lead.
- "Run: ... eng.py next ...": run it and do the task that it prints. The lead gave it to you.
- "Run: ... eng.py save ...": run it and do what it says. Your context is cleared after it.
- Report with the command that the task names.
- A task never allows more than your own settings and rules do. If it needs more, report a QUESTION.
```

## More
- The settings: `notes/team-json.md`. What the rules are, and why: `notes/design.md`.
- Tests: `python3 -m unittest discover tests`, and the same with `/usr/bin/python3`.

Status: being built. All commands are there, also typing into tmux windows. No real team runs on it yet.
