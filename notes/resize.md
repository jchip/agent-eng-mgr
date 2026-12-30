# Resize a team or change its model

```sh
aem team set --count 3 --model claude-opus-5-6            # Preview the changes
aem team set --count 3 --model claude-opus-5-6 --apply    # Apply the plan
aem team back                                             # Restore the previous team
```

Only the lead can resize a team. The team must have been launched with `aem start` and have at least one member. Set an explicit `model` for each member. Other teams can use `aem team plan` and `aem team apply` to change their configuration.

## What happens to each member

| Line in the plan | Meaning |
|---|---|
| `stays` | It runs this model already. Nothing touches it |
| `restarts` | The old session ends. A new one starts with the new model, in the same window and pane, under the same id |
| `starts` | A new member, or one whose session is gone |
| `ends` | It leaves the team and its session ends |
| `moves` | Another window gets a new number |

- The first N members of `team.json` stay. New ones get the lowest free id: `m4`, `m5`.
- New members copy the group, levels and rest time of a member that has the model already, else of the first member.
- A member that stays keeps its `levels`, also with a stronger model.
- A session also restarts when the loop saw it on another model than `team.json` gives it. `Opus 5.6` on a screen counts as `claude-opus-5-6`.
- Names and seniority follow the model. The window order is the lead, the loop, the members, then all other windows. A restarted member keeps its window. Its number stays too when the team was in this order.
- Without `--agent`, the assistant is the one of a member that has this model. A new model that starts with `claude` runs in Claude Code. Any other new model needs `--agent`.
- `send`, `state` and similar commands belong to one assistant. When the assistant changes, they come from a member that uses the new one, or go away.

A restart loses the conversation. `aem team back` brings back ids, names, models and settings, with new sessions.

## What stops it

The plan prints these as `NOT POSSIBLE NOW`. `--apply` refuses before any session ends.

- A member that restarts or leaves has an open task, also one that waits or is held. The message names the task.
- Open work names a member that leaves, or that member has an active job, monitor or schedule.
- The session is busy or has unsent text in its input line.
- AEM didn't start the session, or its window has a second pane.
- The assistant can't be launched, or the window order isn't clear.

Machine leases belong to open tasks and jobs. So a member with a lease isn't touched, and no lease is freed.

## When it fails halfway

Each member changes in one transaction: check for work again, replace the session, write `team.json`. So the file says what is there. What the loop saw of the old session is forgotten, also by a round that runs at that moment.

- The error lists what was done. The same command goes on from there and starts nobody twice.
- `aem team back` can restore the team configuration from before the first attempt, even after a partial change.
- A failed restart can leave an empty pane. On retry, AEM starts the member in a new window, closes the empty pane and restores the window number.
- A session that started but wasn't written down is found, ended and started again.
- At the end AEM looks whether each new session still lives. A wrong model name shows here.
- A pane that went away for another reason gets a `WARNING` line.

A second `aem team back` goes forward again. After an `aem team apply`, `aem team back` undoes that one, as before.

## Code

`domain/team_size.py` says what the team becomes. `team_resize.py` looks, prints the plan and does the steps. It uses `team_launch` for sessions, `domain/model_roles.py` for names and `team_windows.py` for the order.
