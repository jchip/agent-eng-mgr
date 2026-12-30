# Guarded agy input

Use the following argument lists from the repository root. Supply the fixed line on stdin with at most one trailing newline. The adapter does not compose a prompt or decide when to save, clear or compact.

```sh
python3 eng/type_line.py --dir TEAM --from MEMBER --prompt '>'
python3 eng/type_line.py --dir TEAM --from LEAD --prompt '>' --lead
```

| Target | Accepted input |
|---|---|
| A member with `agent` set to `agy` and a configured `send` | Its exact `next` or `stop` line |
| The same member with `manage_context` set to JSON `true` | Also its exact `save` line and `/clear` |
| A lead listed in `meta.lead` with its own `meta.lead_panes` entry | Its exact `notices` line and `/compact` only |

For an eng command, the caller supplies the complete `FixedLine` for that action, program path, team folder and ID. The adapter regenerates the allowed lines and sends only an exact match. The member opt-in depends on team configuration support. The lead switch does not enable member operations.

## Proof before submission

The adapter compares the stored server pin with the target server. It checks member placement or the lead mapping and rejects conflicting member identities. The target must have agy in the foreground, a live pane outside copy mode, an empty active `>` composer, and the default idle shortcut hint and model. A configured member state must also be idle with no known quota exhaustion. Existing timer guards apply.

The fixed-line guard types the literal and waits for the echo. Before Enter, the adapter rechecks identity and pin, server process and start time, session, window, pane, pane process, foreground and width. The cursor must end the exact echoed draft, including spaces across wrapped lines. The dividers must match. For eng commands the original footer must remain, except that the shortcuts hint may disappear in place on a full-width footer.

For slash commands the row immediately below the composer divider must be the sole selected command, marked by `>`, `❯` or `›` and matching the entire requested command. Only recognized command descriptions and the optional unchanged footer are accepted. Missing selection, additional choices, confirmation text and unfamiliar layouts block Enter. The adapter never navigates a menu, approves a request or presses Enter a second time.

## Completion and recovery

Exit 0 means the adapter submitted the line. For `/clear` it also requires two fresh observations of the same pinned, idle pane with the original model and effort. The previous history must have changed to just `New chat` or `New conversation`, with an empty composer and a plain divider or zero context indicator. A cleared draft alone is insufficient. For `/compact`, submission does not prove summarization has finished.

Exit 2 indicates a blocked delivery, 3 depleted quota, 4 an unavailable target and 6 invalid input. An interrupted echo may leave a draft. Exit 5 means Enter was sent for `/clear` but the new chat could not be confirmed. Inspect the pane before retrying. These screen checks use simulated private tmux fixtures. An unrecognized UI requires manual handling.
