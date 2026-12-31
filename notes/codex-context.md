# Codex context delivery

Use this command as `send` and `answer_send` for a member, with flags and values as separate arguments in the configured list.

```text
python3 eng/agents/codex_input.py --dir TEAM_DIR --from MEMBER [--pid PID]
```

The adapter reads one exact fixed line from stdin. Members can receive the existing `aem next`, `aem save`, and `aem stop` lines, plus `/clear`. For a lead, pass `--lead` and use the configured lead ID in `--from`. Lead mode accepts the fixed `aem notices` line and `/compact`. The optional `--pid` pins the foreground Codex process.

For both the native queue and tmux, Codex shows the project before the fixed command. A member or lead sees a line like this one.

```text
(example) Run: python3 /path/to/eng/eng.py next --dir /path/to/team --from m1
```

- The name is `meta.project`. It is used only as one word of letters, digits, `.`, `_` and `-`, at most 40 characters, that starts with a letter or digit. Any other name gives the plain line.
- The adapter adds it after it has checked stdin. Stdin takes the plain line only. A line that has a label already is refused.
- A pane that is too narrow for the longer line gets the plain one. Slash commands never change.
- The echo check and the history reader know the label. AEM excludes a labelled fixed line from user prompt history. A changed command, a second label or extra text still counts as a user prompt.

Delivery requires the pinned tmux server, a verified foreground Codex process, and an empty supported composer. Wrapped drafts, dialogs, active terminal work, and unreadable screens cause refusal. A clear succeeds when a chat with visible history gives way to the blank startup view, seen twice in the same foreground process. The context percentage proves nothing and is ignored. If the footer names the thread, the new chat must also show a different thread ID. The adapter refuses a clear on an already blank chat because there is no visible change to verify. It also refuses one while the footer shows a UUID whose meaning it cannot verify.

## Provider metrics

A custom status provider can hide the model, effort and context. When AEM launches Codex with its snapshot relay, it reads those values from `TEAM_DIR/status/ID.json`. The file must be at most 15 seconds old and newer than the Codex process. The launch arguments of the live foreground process must name it for the member or lead of that pane.

A good snapshot comes before the screen for each value that it has. A value that it lacks stays as the screen shows it.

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
- The snapshot never sets the thread or gives permission to type.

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

[AEM starts new Codex sessions](start-team.md#codex-queue-delivery) with a process-specific footer that includes the thread ID. The adapter accepts that exact launch format with an optional model and, for a lead, its fixed startup command. Existing sessions keep their settings. For sessions you launch yourself, use one of the layouts below.

Codex shows the thread ID as a bare UUID. A branch, project or thread name can look the same. The adapter therefore trusts a UUID only in the place where the process's own `tui.status_line` puts `thread-id`. Either set it in `config.toml` and start plain `codex`:

```toml
[tui]
status_line = ["model-with-reasoning", "current-dir", "git-branch", "context-remaining", "thread-id"]
```

or declare it for one process:

```sh
codex -c 'tui.status_line=["model-with-reasoning","context-remaining","thread-id","status"]'
```

- Known items are `model`, `model-with-reasoning`, `current-dir`, `git-branch`, `context-remaining`, `thread-id` and `status` or `run-state`, in any order. The model and thread ID are required. Another item, a name used twice or a footer that does not fit gives no identity.
- `config.toml` comes from `CODEX_HOME`, or from `.codex` in the home folder. The Codex process and AEM must have the same `HOME`, `CODEX_HOME` and `CODEX_SQLITE_HOME`.
- For manual launches, any other argument, such as `resume`, `--profile` or a second `-c`, gives no identity. So do a `profile` or `status_line_provider` setting and multi-line strings in the file.
- Restart Codex after changing the setting. The adapter reads the file as it is now, not as it was at the start. It does not read project settings either. In both cases the visible footer must still fit the declared layout.

With a verified layout the observer reports the thread as `session`. An empty composer is idle when the placeholder is dimmed and the run state, if shown, is `Ready`. Without a thread ID in the footer there is no `session`, delivery uses guarded tmux input, and a clear is verified by the blank view alone, though owner-paired hooks can still report idle or busy activity for views and scheduling.

## Custom footer

AEM keeps a custom footer and saves the status data that Codex sends to it. Select a local MCP server in `config.toml`.

```toml
[tui]
status_line_provider = { server = "footer", tool = "show" }

[mcp_servers.footer]
command = "/path/to/footer"
args = ["--compact"]
```

- Each new AEM launch adds `-c` overrides for `mcp_servers.footer.command` and `mcp_servers.footer.args`. They start the original command through a small relay. `config.toml` stays unchanged.
- The relay forwards all messages and output unchanged. It saves only the state in `params._meta["com.openai/codex-statusline-state"]` of each `resources/read`.
- `TEAM_DIR/status/ID.json` holds the latest state under the stable team ID. It can include the thread ID, model and token use. Only your user can read it.
- Running sessions and sessions you start yourself keep their settings. Restart a member through AEM to add the relay.
- AEM needs Python 3.11 or later to parse the file. It uses its own Python or one in `/usr/bin`, `/usr/local/bin` or `/opt/homebrew/bin`. The footer still works without one, and AEM saves no snapshot.
- AEM also skips the relay for a URL server, a disabled server, a profile or a malformed file.
- A custom footer does not establish a trustworthy thread identity for the native queue. The snapshot never authorizes input.
- AEM may be unable to verify a blank composer above an arbitrary custom footer. The member can then stay waiting.

## Native delivery

For an eligible fixed message, the adapter checks that the foreground executable supports `queue --thread … --message …` and rechecks the placement, empty composer, and UUID before submission. A missing thread ID or unavailable queue support uses guarded tmux delivery. `/clear` and `/compact` use the guarded composer route. A successful native response confirms enqueueing. [Codex CLI queue reference](https://learn.chatgpt.com/docs/cli/reference#codex-queue)

Different panes can receive commands concurrently. A second delivery to the same pane returns busy (exit 2) before sending. An enqueue attempt ends the delivery, including on error or timeout. If delivery becomes uncertain (exit 5), inspect the pane before taking further action.

In a fresh member chat, run the fixed `aem next` line for the member ID and read the handoff named in its output when present. In a fresh lead chat, run the fixed `aem notices` line for the lead ID to read the team inbox.
