# Guarded agy input

Use the following argument lists from the repository root. Supply the fixed line on stdin with at most one trailing newline. The adapter does not compose a prompt or decide when to save, clear or compact.

```sh
python3 eng/type_line.py --dir TEAM --from MEMBER --prompt '>'
python3 eng/type_line.py --dir TEAM --from LEAD --prompt '>' --lead
```

| Target | Accepted input |
|---|---|
| A member with `agent` set to `agy` and a configured `send` | Its exact `next` or `stop` line |
| The same member with `manage_context` set to JSON `true` | Also its exact `save` line, `/clear` and `/compact` |
| A lead listed in `meta.lead` with its own `meta.lead_panes` entry | Its exact `notices` line and `/compact` only |

For an AEM command, the caller supplies the complete `FixedLine` for that action, program path, team folder and ID. The adapter regenerates the allowed lines and sends only an exact match. The member opt-in depends on team configuration support. The lead switch does not enable member operations.

## Proof before submission

The adapter compares the stored server pin with the target server. It checks member placement or the lead mapping and rejects conflicting member identities. The target must have agy in the foreground, a live pane outside copy mode, an empty active `>` composer, and the default idle shortcut hint and model. A configured member state must also be idle with no known quota exhaustion. Existing timer guards apply.

tmux types the text only if the server, session, window, pane, process, width and cursor are still the ones that were checked.

## One Enter

agy can interpret Enter during a paste as a line break. AEM waits for two identical screen readings a quarter second apart, up to three seconds. It then sends one Enter. The submission does not depend on a match against the rendered command, footer or menu labels.

### When AEM withholds Enter

- The member, lead mapping, server pin or configured state changed.
- The pane has another process or width, is in copy mode or no longer runs agy. tmux checks this again in the same step that sends Enter.
- An approval opened after the text was typed. Enter would answer it.

The adapter knows approvals by the rows `Requesting permission for:`, `Run this command?`, `Grant requested permission?` and `Press Enter to confirm or Esc to cancel`, and by the dialogs that the observer reads. An approval with other words is not recognized. If somebody types in the pane during the wait, that text is submitted too.

The adapter never navigates a menu, approves a request or presses Enter a second time.

## Completion and recovery

Exit 0 means the adapter submitted the line. For `/clear` it also requires two fresh observations of the same pinned, idle pane with the original model and effort. The history must have changed and the composer must be empty. The adapter accepts `New chat` or `New conversation` alone with a plain divider or zero context indicator. It also accepts the native startup banner alone with full-width plain dividers and a matching model and effort in the default auto footer. An unchanged welcome screen or a cleared draft alone is insufficient. For `/compact`, submission does not prove summarization has finished.

Exit 2 indicates a blocked delivery, 3 depleted quota, 4 an unavailable target and 6 invalid input. A block after typing leaves a draft. Exit 5 means that Enter may have been sent without a confirmation, or that Enter was sent for `/clear` but the new chat could not be confirmed. Inspect the pane before retrying. These screen checks use simulated private tmux fixtures. An unrecognized UI requires manual handling.
