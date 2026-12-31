# Codex context delivery

Use this command as `send` and `answer_send` for a member, with flags and values as separate arguments in the configured list.

```text
python3 eng/agents/codex_input.py --dir TEAM_DIR --from MEMBER [--pid PID]
```

The adapter reads one exact fixed line from stdin. Members can receive the existing `aem next`, `aem save`, and `aem stop` lines, plus `/clear`. For a lead, pass `--lead` and use the configured lead ID in `--from`. Lead mode accepts the fixed `aem notices` line and `/compact`. Automatic
[lead checkpoints](lead-cache.md#optional-automatic-lead-checkpoints) use the
same guarded composer with a verified thread and a final check of the pasted
command and handoff. The optional `--pid` pins the foreground Codex process.

For both the native queue and tmux, Codex shows the project before the fixed command. A member or lead sees a line like this one.

```text
(example) Run: python3 /path/to/eng/eng.py next --dir /path/to/team --from m1
```

- The name is `meta.project`. It is used only as one word of letters, digits, `.`, `_` and `-`, at most 40 characters, that starts with a letter or digit. Any other name gives the plain line.
- The adapter adds it after it has checked stdin. Stdin takes the plain line only. A line that has a label already is refused.
- A pane that is too narrow for the longer line gets the plain one. Slash commands never change.
- The history reader knows the label. AEM excludes a labelled fixed line from user prompt history. A changed command, a second label or extra text still counts as a user prompt.

Delivery requires the pinned tmux server, a verified foreground Codex process, and an empty supported composer. Wrapped drafts, dialogs, active terminal work, and unreadable screens cause refusal. A clear succeeds when a chat with visible history gives way to the blank startup view, seen twice in the same foreground process. The context percentage proves nothing and is ignored. If the footer names the thread, the new chat must also show a different thread ID. The adapter refuses a clear on an already blank chat because there is no visible change to verify. It also refuses one while the footer shows a UUID whose meaning it cannot verify.

## Statusline providers

When AEM launches a Codex member or lead, it selects its built-in MCP footer if the user configuration selects no provider and the server name `aem_status` is free. The footer shows the model, reasoning level, context remaining, thread ID, and run state when available.

If the user selected an eligible local stdio provider, AEM keeps that provider and tool and runs the original command through its relay. The relay also wraps the built-in provider. It passes MCP messages and output through and saves the latest status snapshot to the private `TEAM_DIR/status/ID.json` for the member or lead.

These settings apply to each AEM launch through command-line overrides. A running lead picks them up at its next launch through AEM. Codex sessions you start yourself use their own settings.

AEM skips provider overrides for a profile, a reserved server-name conflict, or a configuration it cannot read or parse. Reading an existing TOML file requires a trusted Python 3.11 or later. A selected provider with a URL, a disabled server or tool, or an unsupported command uses its existing settings without the relay.

## Provider metrics

AEM can read model, effort, and context from the relay's snapshot. The file must be at most 15 seconds old and written after the Codex process started. The live foreground process's launch arguments must name the snapshot for the member or lead in that pane.

A valid snapshot can supply the exact used-token count and context window size, separately from the remaining percentage. AEM uses the screen for fields the snapshot omits.

| Snapshot field | Reading |
| --- | --- |
| `thread.model.id`, or `display_name` without an ID | `model` |
| `thread.model.reasoning_level` | `effort` |
| `thread.usage.context.used_percentage` | `context_left` |
| `thread.usage.context.used_tokens` | `context_used_tokens` |
| `thread.usage.context.context_window_size` | `context_window_size` |

- AEM never works out a token count or window size from a percentage.
- If the screen shows the same model, it stays the source, so a changed model still updates the role. A different snapshot model is for display and never changes a role. The effort on the screen is then dropped, because it belongs to the other model.
- A malformed field, another thread, an old file or another process rejects the whole snapshot. AEM then uses the screen alone.
- The observer takes its session ID from a verified visible footer. Native queue delivery checks the snapshot's thread separately.

## Reported state

Codex can report its own state. AEM prefers it when the screen reads as idle or busy.

| Signal | Idle | Busy |
| --- | --- | --- |
| Snapshot `thread.agent.state` | `ready` | `starting`, `working`, `thinking`, `waiting` |
| Lifecycle event (`codex-<thread>.event.json` or `codex-<pid>.owner.json`) | `Stop` | `UserPromptSubmit` |

- AEM checks each available signal separately. It must be at most 15 seconds old and newer than the Codex process. The process must belong to the member or lead of that pane, in this team.
- With a verified footer or good snapshot, only the thread lifecycle file counts alongside the snapshot, and the relay or thread result stays authoritative.
- Without a verified thread, AEM can still use a hook when the foreground Codex process ran it directly or through one shell. AEM checks the process ID and start time, rejects conflicting thread IDs, and ignores events superseded by a newer thread event.
- A shared app server can run hooks for several terminals. Its process ID cannot identify a terminal. Without a matching thread or relay, AEM falls back to the pane.
- For a hook matched by process, a `Stop` can outweigh stale working text above an empty composer. A busy footer, unanswered prompt, draft, or dialog still blocks that change. Scheduling and status views use the result. Delivery checks the live composer independently.
- The newest signal decides. If it is unknown, AEM uses the screen. `SessionStart` counts as unknown because Codex also sends it for a compaction.
- An old event proves nothing. An interrupted turn sends no `Stop`, so its `UserPromptSubmit` would otherwise look busy forever.
- Drafts, dialogs, copy mode, a shell and unreadable screens keep their state. Each delivery still checks the live composer.

## Thread identity

AEM launches Codex with a declared status-line layout that includes the thread ID. Its built-in MCP footer uses the same field order. The adapter verifies the footer layout against the AEM launch format, including an optional model and, for a lead, its fixed startup command. See [Codex queue delivery at startup](start-team.md#codex-queue-delivery).

Codex shows the thread ID as a bare UUID. A branch, project or thread name can look the same. To verify an ID on screen, the adapter checks the slot where the process's own `tui.status_line` puts `thread-id`. For a manually started plain `codex`, that layout can come from `config.toml`.

```toml
[tui]
status_line = ["model-with-reasoning", "current-dir", "git-branch", "context-remaining", "thread-id"]
```

The layout can also be declared for one process.

```sh
codex -c 'tui.status_line=["model-with-reasoning","context-remaining","thread-id","status"]'
```

- Known items are `model`, `model-with-reasoning`, `current-dir`, `git-branch`, `context-remaining`, `thread-id` and `status` or `run-state`, in any order. The model and thread ID are required. Another item, a name used twice or a footer that does not fit gives no identity.
- `config.toml` comes from `CODEX_HOME`, or from `.codex` in the home folder. The Codex process and AEM must have the same `HOME`, `CODEX_HOME` and `CODEX_SQLITE_HOME`.
- For a plain manual launch, a profile, selected provider, or multiline string makes the user file ineligible. Manual launch arguments such as `resume`, `--profile`, and a second `-c` prevent layout verification.
- Restart Codex after changing the setting. The adapter uses the current user file and skips project settings. The visible footer must fit the declared layout.

With a verified layout the observer reports the visible thread as `session`. The adapter still checks for an empty composer, a dimmed placeholder when present, and `Ready` when the layout declares a run state. A custom footer can make the composer hard to verify and leave delivery waiting.

## Native delivery

Native queue delivery requires an eligible fixed line, a verified idle and empty composer, and a thread ID. Without a relay, the adapter uses the ID from a verified footer. With a relay, it requires a valid snapshot from that foreground process, at most 15 seconds old and reporting `ready`. The snapshot must match any verified footer ID. With a custom layout, the snapshot can supply the ID if the screen below the composer shows no conflicting UUID.

The adapter checks that the foreground executable supports `queue --thread … --message …`. Immediately before submission it rechecks the executable, launch settings, pane placement, composer, and the relay's fresh ready identity when present. A disagreement with a verified footer or a change during recheck stops delivery. A missing usable ID or unavailable queue support can use guarded tmux input. A verified welcome screen, `/clear`, and `/compact` use the guarded composer route. [Codex CLI queue reference](https://learn.chatgpt.com/docs/cli/reference#codex-queue)

For guarded tmux input, all trust comes before the typing. The pane, process and idle empty composer are checked twice, then tmux types the line only at the same cursor. AEM waits 0.6 seconds, checks the pinned pane and foreground process again and sends Enter once. It does not compare the text, cursor, menu, transcript or footer after typing. Two things stop the Enter, and the text then stays in the composer:

- The pane or foreground process changed, or tmux is in a mode.
- An approval dialog stands at the bottom of the screen. That is a last row with `press enter to confirm`, or numbered yes and no choices with one selected.

After Enter, an empty composer must appear. After `/clear` it must be a new blank chat. AEM never types or presses Enter again. For a lead, a failure names its stage: `before-paste`, `before-enter`, `submission`, `queue` or `timeout`.

Different panes can receive commands concurrently. A second delivery to the same pane returns busy (exit 2) before sending. An enqueue attempt ends the delivery, including on error or timeout. If delivery becomes uncertain (exit 5), inspect the pane before taking further action.

In a fresh member chat, run the fixed `aem next` line for the member ID and read the handoff named in its output when present. In a fresh lead chat, run the fixed `aem notices` line for the lead ID to read the team inbox.
