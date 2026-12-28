# agent-eng-mgr

`eng` runs the mechanical work of a team of AI coding agents: tasks, hand-outs, machines, idle members, contexts.
A lead (a person or an agent) decides. `eng` never approves, judges, pushes or deletes.

- Python, standard library only.
- One loop, one round a minute. Tasks live in one SQLite file.
- Everything about a team is in its `team.toml`, outside this repo. Start from `team.example.toml`.

Status: being built. See `notes/README.md`.
