# Status lines and lifecycle hooks

The AEM lead can preview, install, or restore the user-level integration for the assistants on the team. The same installation serves all projects on that machine.

```sh
aem team integrate --from LEAD
aem team integrate --apply --from LEAD
aem team integrate --restore --from LEAD
aem team integrate --apply --restore --from LEAD
```

Without `--apply`, the command shows the plan. Apply installs the integration, or removes the AEM entries when used with `--restore`. Repeating apply leaves an existing installation in place and retries deferred member restarts. Run apply again after moving the AEM checkout to update the installed command paths. Resolve any reported configuration conflicts and rerun the command.

A successful `--apply` opts this team into startup checks for the assistant types it covered. At each normal live loop startup, AEM rechecks their settings, repairs missing integration and retries deferred member restarts. This requires the same team folder, checkout, user, home and Codex home, and the original lead must still be a lead. `--restore --apply` ends the opt-in even if a settings conflict prevents restoration.

The command reports status and lifecycle signals seen in this project. Automatic restarts are limited to AEM-owned member sessions that pass the live ownership and safety checks. Busy or unverifiable members may need a later retry or a manual restart. Leads use the changes at their next launch. AEM leaves Codex user TOML intact. Review and trust newly installed Codex hooks in Codex before expecting events. [Codex hook trust](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks)

If a restart stops an idle assistant and the original interactive shell takes time to return, AEM waits up to `ENG_PROMPT_TIMEOUT` seconds (default 30). When AEM cannot verify the prompt or launch, it reports the deferred restart. Check the original pane, preserve any draft and leave the shell at its original empty prompt in the project directory. A right-side prompt or other text after the cursor can prevent verification. Repeat the same apply command. AEM retries in the same verified shell without stopping another process. Ordinary rounds leave it alone.

The preview and apply also warn about two agy setups. They change nothing in either case.

- **A custom member whose commands point to agy, without `"agent": "agy"`.** AEM treats it as an unknown tool and skips it. If it runs agy, add the field with `aem config` and run the command again.
- **A `statusLine` without `"stack_with_default": true`.** It replaces agy's own footer, which can hide that agy is idle. Check that `aem status` shows resting agy members as idle. If it shows them as unreadable, set the option.

## Files and routing

| Assistant | User settings | Signals |
| --- | --- | --- |
| Claude Code | `~/.claude/settings.json` | Wrapped status line and lifecycle hooks |
| agy | `~/.gemini/antigravity-cli/settings.json` and `~/.gemini/config/hooks.json` | Wrapped status line and lifecycle hooks |
| Codex | `hooks.json` in `$CODEX_HOME` or `~/.codex` | Lifecycle hooks and [statusline snapshots from AEM launches](codex-context.md#statusline-providers) |

The Claude Code and agy wrappers save the latest raw JSON to `status/<assistant>-<session>.json` and forward the same bytes to the original command. They preserve that command's output and exit status even if capture fails. They use `workspace.project_dir` from the JSON. The lifecycle recorder uses the hook's `cwd` or a single declared agy workspace. It writes only validated IDs, the event and timestamp, and optional flags or counts to `status/<assistant>-<session>.event.json`. Its response is `{}`, with no hook decision. Both routes use the nearest `.temp/eng-mgr/team.json` within the repository and skip unsafe paths. Teams outside that layout need their own routing.

Each agy status line also writes `status/agy-<pid>.owner.json` with the conversation ID and the start time of the agy process that ran it. The ID is empty after a clear. AEM shows context only when this file matches the live agy and `status/agy-<conversation_id>.json` names the same conversation and project and is not older than the process. When the pane starts with an interactive shell, AEM verifies that agy belongs to the shell's foreground job on the pane's terminal. Ambiguous foreground jobs and conversations claimed by multiple live processes have no context reading.

These files stay valid while agy is quiet, so a long wait or an AEM restart keeps the last reading. There is no age limit. A new, resumed or cleared agy shows no context until its first status line event for the current conversation.

Restore reinstates the exact original status command and preserves other populated entries and later edits. JSON is reformatted with two-space indentation. A file created during setup may remain as `{}`. Restore can also remove an originally empty hook group or an empty list for an installed event. agy settings and hooks are separate writes, so retry apply or restore if one write fails. A project-level Claude `statusLine` can override the user wrapper.

The status-line-only helper remains available as `python3 examples/statusline_setup.py install claude` or `python3 examples/statusline_setup.py install agy`. Use `restore` in place of `install` to remove just that wrapper.

## Scheduling, views, and context

For Claude Code, the native live session file remains primary. When its status is missing or unknown for a verified session, AEM uses that session’s latest project hook event for the dashboard and scheduling. `UserPromptSubmit` indicates busy. A `Stop` with no background tasks or scheduled jobs indicates idle. `SessionStart` alone cannot establish that the session is idle. A verified status-line snapshot for the current session and project also supplies model, effort, window capacity, input and output token totals, and percent remaining, while AEM still uses transcript token counts to decide when to reset the session.

For agy, AEM pairs the live foreground process to its status-line snapshot and lifecycle hooks. The snapshot supplies `agent_state`, model, effort, window capacity, input and output token totals, and percent remaining. Lifecycle hooks add `PreInvocation` as busy and `Stop` as idle or busy according to its `fully_idle` flag, while `SessionStart` clears older readings. AEM uses the newest valid report. It checks file modification times for events in the same second and chooses busy on an exact tie. Dialogs, waiting states, and other input blocks remain in effect.

For Codex, a normal AEM launch uses its built-in MCP footer when no provider is selected and preserves eligible custom stdio providers. Both use the status relay. A fresh snapshot can supply the model, effort, exact used-token count, window capacity, remaining percentage, and run state. AEM checks lifecycle events against the thread or the foreground process. A shared app server alone cannot identify the member. AEM uses the pane when it cannot match a signal. See [Codex statusline providers](codex-context.md#statusline-providers).

Across all assistants, active token usage (`used`) stays distinct from display-only input, output, and used totals, and AEM never infers token counts from percentages or percentages from token counts. Each assistant also keeps its own delivery checks and independent composer, draft, dialog, and permission protections regardless of what status or hook signals report.
