# Start a configured team

From the project, run `aem start`. Use `aem start --dir TEAM_DIR` to pick an existing folder explicitly. The usual `ENG_DIR` and main checkout defaults also work. The folder must already contain a valid `team.json`. Leave the pane fields out for a new setup. Use `meta.repo` to choose the working directory, otherwise start from the directory where the assistants should work.

AEM uses tmux unless [`meta.terminal`](team-json.md#terminal) selects Zellij. The next two paragraphs are about tmux. See [Zellij teams](#zellij-teams) for the other.

Inside tmux, run the command from the session where the team should work. It checks the caller’s socket, server PID, session ID and pane ID. A stale caller pane, linked window, session group or conflict with the team’s configured server blocks startup. When the settings name no socket, the command saves the verified one. The lead windows come first, then the loop and members in team order, starting at the session’s base index. Your shell and other windows keep their programs and relative order at the end. The active window stays selected.

Outside tmux, a first start opens a detached `aem-PROJECT` session. Attach with `tmux attach -t aem-PROJECT` using the printed session name. For a named server, put `-L NAME` before `attach`, or use `-S SOCKET` for a socket path.

**The first explicit start enables live dispatch when the team has no saved mode.** To start paused, set `aem mode off --from lead` first, using your configured lead ID. Use `aem mode dry --from lead` for observation without delivery. Startup preserves each saved mode and prints the mode, server, session, windows and pane IDs.

* Members start before the loop and leads. Numbered members launch first. Managed members use the names assigned from their model roles. Each member receives its ID in `ENG_MEMBER` and the team folder in `ENG_DIR`.
* Each new lead starts in its own window with one fixed `Run: python3 …/eng.py notices --dir … --from …` command. Member launches have no prompt. The team folder and program paths must be valid for fixed commands.
* The loop window runs the normal supervised `aem run`. Closing a window can leave the supervisor running. Use `aem run --stop` to request shutdown.

Each new tmux window or Zellij tab opens an interactive shell first. AEM checks for an empty Bash or Zsh prompt, then runs the quoted command there. A multiline prompt can end with a line containing just `❯` and a space. When the program exits or you interrupt it, press Up in that same shell to recall the command. Keep shell history enabled. If the shell uses a custom prompt that AEM cannot verify, startup stops.

To use a lead you started yourself, run `aem start --from LEAD` inside its pane. AEM verifies the caller's process ancestry and checks the pane against the team's roles. It records the verified lead pane as borrowed and starts the missing loop and assistants around it. After tmux restarts on the same socket, or Zellij with the same session name, run the same command from the live lead pane to refresh the server pin. Pane numbers from the previous server are discarded.

Install and sign in to the selected CLIs first. The built-in adapters use [Claude Code](https://code.claude.com/docs/en/cli-reference), [Codex](https://developers.openai.com/codex/cli/reference/) and [agy](https://antigravity.google/docs/cli/reference/). Claude is the default. Select another assistant for each member with `agent` and for each lead with `meta.lead_agents`, [in any mix](reference.md#mix-assistants). A member's `model` or a lead's entry in `meta.lead_models` supplies a single `--model` argument. Otherwise `meta.model_defaults` can supply a model by assistant ID. With neither setting the CLI uses its own default. Claude sessions get `--name`. The agy lead uses `-i` for interactive startup. A custom tool needs a built-in launch adapter. Startup cannot answer a login, trust or permission prompt.

## Zellij teams

Set `"terminal": {"adapter": "zellij", "session": "example"}` in `meta`, without `meta.tmux`. Assistants mix as they do in tmux.

- **The session must exist.** AEM creates none. Open it with `zellij --session example`, then run `aem start` in it or from outside.
- **One tab per program.** AEM opens each tab in the background and leaves your active tab selected. A lead you started yourself needs a tab of its own.
- **Input needs clear evidence.** AEM types only into a pane whose process and cursor it can read. It refuses split, synchronized, suppressed or held launch targets.
- **Stay attached.** Composer delivery to Codex refuses a detached session.
- **Tab numbers run from 1 without gaps.** A `window` number beyond the number of tabs is refused. Your other tabs keep their relative order.
- **Unproved work is left alone.** AEM removes no dead pane. It also refuses to end or retry a launch that has no shell record in `launch.json`.
- **A small race remains.** Zellij checks a pane and writes to it in two separate calls. tmux does both in one.

This was tested with private Zellij 0.45.1 sessions and stand-in assistants. Delivery to a real Codex in Zellij and a complete supervised start are still unverified.

## Codex queue delivery

AEM starts each new Codex lead and member with a [per-process status line](https://developers.openai.com/codex/config-reference/) before the optional `--model` argument.

```sh
codex -c 'tui.status_line=["model-with-reasoning","context-remaining","thread-id","status"]'
```

This keeps the model, reasoning level, remaining context and run state visible alongside the thread ID. AEM leaves global settings and existing sessions alone. If the footer is clipped, widen the pane so the complete ID and run state fit.

With a verified thread and an idle, empty composer, AEM can queue fixed commands directly. A missing ID or unavailable queue support leaves the usual guarded input checks in place. Slash commands still use the composer. After a queue attempt, AEM requires a receipt for that thread and never retries by typing. See [Codex delivery](codex-context.md#native-delivery).

## Add one assistant

From the running team's pinned lead pane, preview `aem team add helper --agent agy --model MODEL`. Repeat with `--apply` to open one detached window in that session. The command works for teams you launched yourself. It adds one member to `team.json` and keeps existing windows in place.

The new member inherits the group and levels of an existing member using the same assistant, or the first member if there is no match. An empty roster uses the team's levels and an available `workers` group name. Built-in pane assistants get their guarded `send` and `answer_send` commands and context management. The CLI uses the supplied model for launch and the member ID for `ENG_MEMBER`.

AEM waits up to 30 seconds for a verified empty prompt in a new shell. Set `ENG_PROMPT_TIMEOUT` to a positive number of seconds in the environment of the command to change this. For example, use `ENG_PROMPT_TIMEOUT=60 aem team add helper --agent agy --model MODEL --apply` for a slow shell theme.

After the first prompt timeout, leave the window untouched. Repeat the same command from the same lead, keeping any `--lead-pane` and `--from` options. You can increase the timeout for this retry. AEM checks the recorded session, window, pane, shell process and directory before using that shell again. A second timeout or a failed check during submission ends the attempt. Before typing, AEM can remove its own unchanged window only if it verifies the empty prompt again. If verification fails, inspect the window. AEM leaves drafts, extra panes and running programs alone.

If the window opened but the member settings could not be saved, repeat the same command. AEM verifies the window from its launch record before completing the addition. An unrelated window using the member's name blocks the operation.

A detached lead command can use `--from LEAD --lead-pane %N` with its configured lead pane. Keep the `TMUX` environment for the team's server and session, or `ZELLIJ_SESSION_NAME` for a Zellij team. AEM checks the pane's current process and assistant against the lead cache pin before opening the window. A different live caller pane or member identity blocks this route.

## Recovery

To recover one member that AEM launched and whose assistant has exited, use the member ID and your lead ID.

```sh
aem team recover MEMBER --from LEAD
aem team recover MEMBER --apply --from LEAD
```

The first command checks the original shell without typing. The second starts a fresh assistant there using the configured model. This works alongside manually attached assistants. It leaves other windows and the team configuration alone. AEM must verify the original server, pane, shell process, directory and empty prompt. A termination notice can leave the prompt indented. Keep any draft safe before retrying. A running assistant, conflicting identity, pending work or reset blocks recovery. For a recorded integration retry, repeat the original `aem team integrate --apply` command instead.

For an indented zsh prompt in tmux, AEM requires bracketed paste so the editor can draw the whole wrapped command at once. AEM checks the complete visible line before sending Enter. If an earlier attempt left a draft, do not press Enter. Inspect the input and save anything you need. Once you know the draft can be discarded, cancel it locally (normally Ctrl-C at a zsh prompt). Repeat preview and apply from the empty prompt. AEM never clears or submits a preexisting draft.

Repeat `aem start` to check the team and restore missing panes. The command keeps verified running assistants, including their conversations, and restores just the dashboard if the supervisor survived. A newly launched assistant starts a fresh session. A change of model takes effect on the next launch.

The command writes member `pane`, `meta.lead_panes` and `meta.loop_pane` in `team.json`. Keep `launch.json` with that folder. It records each launch separately so a retry after partial startup can find its work. AEM checks the server, session, window and pane. It records the PID, birth time and executable separately for the shell and the foreground program. An explicit start can reuse a verified empty shell in the original directory. A manually relaunched program stays under your control. AEM keeps borrowed lead panes separate from programs it owns. Before retrying after a refusal, inspect any conflicting session, moved window, replacement shell or unverifiable process. A manually managed team can keep using `aem run`.
