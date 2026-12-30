# Window order

`eng team reshuffle` puts the team's tmux windows first and closes the gaps. Only the lead can use it.

```sh
eng team reshuffle                        # the plan, nothing changes
eng team reshuffle --apply                # does it
eng team reshuffle --loop-pane %7         # names the loop's pane when no running loop is found
```

| Before | After |
|---|---|
| team 1, 2, 3, 4, 7 and others 5, 8 | team 1 to 5 and others 6, 7 |

## The order

1. The leads, as in `meta.lead`. Their panes come from `meta.lead_panes`.
2. The loop.
3. The members, as in `team.json`.
4. All other windows of the same session, in the order they had.

The first number is the session's `base-index`. A window with two of these roles counts once, at the first. The new numbers go to `members.<id>.window`, so `eng team apply` keeps them. A member is left out when it has no window because it is out, or because `eng` reaches it without tmux. It then loses its old number in `team.json`.

## The loop's pane

`meta.loop_pane` names it, or `--loop-pane` when nothing is saved. Without either, `eng` looks for the running supervisor by the token in `loop.lock`, and takes the pane that it was started in. If a running loop is found in another pane than the one named, `eng` refuses. If the loop moved, correct `meta.loop_pane` with `eng config`. The loop may share a window with a lead or a member, in a pane of its own.

## What stays

- Names, panes, window ids and running programs stay. No window is closed.
- The selected window never moves. The others move around it.
- `last-window` can forget a window that moved. An alert mark on a moved window can go too.

## When it refuses

- A lead, the loop or a member that isn't out has no known pane, or its pane is in another session.
- `--loop-pane` differs from `meta.loop_pane`, or the loop's named pane is a lead's or a member's.
- A window is linked to a second place, or the session is in a session group.
- tmux restarted since the panes were confirmed. `eng config` confirms them.
- The settings or the windows changed after the plan.

All moves go to tmux as one command list. tmux first compares the session with the plan, and moves nothing if a window, a pane or the selection is different. If a move fails in the middle, `eng` says so and leaves `team.json` as it was. The other windows still have their order then, so the next run completes it.

There is no undo. `eng team back` still brings back the names and members from before the last `eng team apply`, but with the new window numbers. A settings file that you prepared before a reshuffle has the old numbers. Take a fresh `eng config` first.

## For other code

`team_windows.reshuffle(cfg, apply=False)` returns the settings with the new numbers, and the lines of the plan. Give it the settings from `loop.placed`, with `meta.loop_pane` if it is known. It writes no file and no database. Don't save what it returns: `loop.placed` adds fields that `team.json` can't have. Copy the `window` numbers, as `shuffle.reshuffle` does.
