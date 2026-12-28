# agent-eng-mgr

`eng` runs the mechanical work of a team of AI coding agents: tasks, hand-outs, machines, idle members, contexts.
A lead (a person or an agent) decides. `eng` never approves, judges, pushes or deletes.

- Python, standard library only.
- One loop, one round a minute. Tasks live in one SQLite file.
- Everything about a team is in its `team.toml`, outside this repo. Start from `team.example.toml`.

## Use
Needs Python 3.11 or newer.

```
cp team.example.toml ~/my-team/team.toml     # then write your team into it
export ENG_TEAM=~/my-team/team.toml
python3 eng/eng.py add "Repair the parser" --kind code --needs-look --from lead
python3 eng/eng.py next --from ada
python3 eng/eng.py report 1 DONE "repaired, 12 tests green" --file report.md --from ada
python3 eng/eng.py status
```
`python3 eng/eng.py --help` lists all commands. Tests: `python3 -m unittest discover tests`.

Built so far: tasks, reports, machines and status. The loop and `eng wait` are not built yet.

Status: being built. See `notes/README.md`.
