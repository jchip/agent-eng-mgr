# Set up AEM as the project lead

Use the roster in the owner's prompt. Count members separately from the lead. Resolve model names against the installed assistants and the available account models. For agy, use `agy models`. Ask only about missing or ambiguous choices.

- **Levels** are the task levels a member accepts. “Up to medium” means `["low", "medium"]`.
- **Seniority** comes from the [model](model-roles.md). A task may require a minimum rank.
- **Reasoning effort** is an assistant setting. Use a supported option when requested, such as an agy model ID that includes effort. AEM has no general effort flag. Report any setting you couldn't verify.

## Prepare the project

Reuse the requested AEM checkout or clone it alongside the project. Check Git, tmux (or Zellij if the owner chose it), Python 3.9 or newer and the requested assistant commands. Leave authentication, trust and permission prompts to the owner. Use absolute paths with letters, numbers and `._-/` for fixed commands.

```sh
AEM=/path/to/agent-eng-mgr
PROJECT=/path/to/my-project         # the main checkout
TEAM="$PROJECT/.temp/eng-mgr"
```

Work from the main checkout. Check whether `ENG_DIR` already points to a team for this project.

```sh
cd "$PROJECT"
"$AEM/aem" config --dir "$TEAM"
```

If a team exists, check `aem status` and its roster. Preserve running sessions and use the existing lead for any requested [changes](reference.md#change-the-team). For a new team, run the following only after confirming that no team exists.

```sh
"$AEM/aem" init --dir "$TEAM"
```

Before launching assistants, make sure their project instructions include the [member commands](reference.md#tell-the-members) and [team chat](chat-plan.md) (`aem inbox` and `aem chat`). Preserve existing rules, add missing instructions once and keep permissions unchanged. A lead receiving the fixed `eng.py notices` command should run it, read its handoff if present, and follow up on the team's work.

## When a member waits on a task

Tell members that AEM may send `/compact` once during a [long task wait](team-json.md#compaction-during-a-task-wait). Being idle on a running task is not a wait. This summarizes the conversation and leaves the task and its wake-up in place. Never type into a draft or an approval prompt.

If the next step needs the exact conversation, add `--no-compact` to the command that starts **that wait only**. Choose the matching example and substitute the actual task, member and wait details.

```sh
"$AEM/aem" report 7 QUESTION "Which format should I use?" --no-compact --dir "$TEAM" --from m1
"$AEM/aem" report 7 QUESTION "WAIT 14:30 retry later" --no-compact --dir "$TEAM" --from m1
"$AEM/aem" until 7 --file run.log --match "DONE" --by 14:30 --no-compact --dir "$TEAM" --from m1
```

A `RED` report also accepts the flag if it leaves the task waiting for the lead. Omit it with `RED --keep`, which continues the task. `idle-ok` has no such flag.

The choice survives a loop restart and ends with this wait. It does not carry over to a new assignee or a later wait on the same task. Leave the flag off by default and keep the member's `manage_context` setting unchanged.

## Choose the lead

Use tmux unless the owner asks for Zellij. For Zellij, follow [Use Zellij](#use-zellij). If you are outside tmux, follow [Start a new lead](#start-a-new-lead). Inside tmux, identify your own pane and the team's server. Check the process tree and working directory as well as the environment, especially if your tool runs in a detached shell.

```sh
tmux display-message -p -t "$TMUX_PANE" '#{pane_id} #{session_id} #{socket_path} #{pane_pid} #{pane_current_path}'
```

If the pane or server conflicts with the session you can verify, resolve the mismatch before continuing. Never adopt another assistant's pane.

## Use your current pane

Write `$TEAM/setup.json` using your project name, main checkout, lead assistant ID, pane ID and tmux socket path. Start with an empty roster.

```json
{
 "meta": {
  "project": "example",
  "repo": "/path/to/my-project",
  "lead": ["lead"],
  "lead_agents": {"lead": "claude"},
  "lead_panes": {"lead": "%7"},
  "tmux": "/path/to/socket"
 },
 "levels": ["low", "medium", "high"],
 "kinds": {
  "code": {"level": "medium", "helper": "lead"},
  "look": {"level": "medium", "helper": "lead"}
 },
 "members": {}
}
```

```sh
"$AEM/aem" config "$TEAM/setup.json" --dir "$TEAM" --from lead
```

Start the loop once in its own window. Save the returned pane ID for `meta.loop_pane`. New teams start in dry mode.

```sh
SESSION=$(tmux display-message -p -t "$TMUX_PANE" '#{session_id}')
tmux new-window -d -P -F '#{pane_id}' -t "$SESSION:" -n loop -c "$PROJECT" "$AEM/aem" run --dir "$TEAM"
```

If your tool runs outside your pane's process tree, use the [detached lead option](start-team.md#add-one-assistant). While the new team is empty, run `"$AEM/aem" mode live --dir "$TEAM" --from lead` and wait for a round to verify the lead. Keep the same tmux environment and append `--lead-pane %N` with your verified lead pane ID to both commands below. Do not add tasks during setup.

For each member, choose a unique ID, adapter and model ID. Read the preview before applying it.

```sh
"$AEM/aem" team add m1 --agent codex --model MODEL --dir "$TEAM" --from lead
"$AEM/aem" team add m1 --agent codex --model MODEL --dir "$TEAM" --from lead --apply
```

AEM records the new window and configures delivery. If the command fails after opening a window, inspect the error and retry the identical command once the cause is fixed. AEM checks its launch record before resuming.

Save a fresh copy of the configuration. Each member inherits levels and a group, so check them against the requested roster.

```sh
"$AEM/aem" config --dir "$TEAM" > "$TEAM/setup.json"
```

Edit the member `levels` and `group` as needed and add `loop_pane` to `meta`. Keep every recorded pane and sender. Save the changes and proceed to [Verify the team](#verify-the-team).

```sh
"$AEM/aem" config "$TEAM/setup.json" --dir "$TEAM" --from lead
```

For recovery, run `"$AEM/aem" start --dir "$TEAM" --from lead` in your lead pane. It [borrows your pane](start-team.md#start-a-configured-team), keeps the members it can verify and restores what is missing. It refuses a loop that you started by hand and that still runs.

## Use Zellij

Read the [limits](start-team.md#zellij-teams) first. The session must already exist. Check `ZELLIJ_SESSION_NAME` and `ZELLIJ_PANE_ID` in your own pane, and make sure that your tab has no other pane.

Use the configuration above with these changes. Leave out `tmux` and `lead_panes`, and fill in the roster as in step 2 of [Start a new lead](#start-a-new-lead).

```json
{"terminal": {"adapter": "zellij", "session": "example"}}
```

This goes inside `meta`. Save the file, set the mode and start the team from your pane. AEM borrows your pane as the lead and opens a tab for the loop and for each member.

```sh
"$AEM/aem" config "$TEAM/setup.json" --dir "$TEAM" --from lead
"$AEM/aem" mode off --dir "$TEAM" --from lead
"$AEM/aem" start --dir "$TEAM" --from lead
```

Then [verify the team](#verify-the-team).

## Start a new lead

Outside tmux, `aem start` creates a detached session with a new lead. Conversation history stays with the original assistant.

1. Use the configuration above without `lead_panes` and `tmux`. Choose the lead assistant in `meta.lead_agents` and its model in `meta.lead_models`, for example `{"lead": "MODEL"}`.
2. Fill in the roster using [Mix assistants](reference.md#mix-assistants). Include each member's `model`, `levels`, `group` and `manage_context`. Copy the `send` and `answer_send` settings for Codex and agy, replacing all paths and IDs.
3. Write a brief handoff under `$TEAM` with the goal, roster, paths, outstanding decisions and verification steps. Include its location in the lead's project instructions for the initial `notices` command. Start paused to allow for logins.

```sh
"$AEM/aem" config "$TEAM/setup.json" --dir "$TEAM" --from lead
"$AEM/aem" mode off --dir "$TEAM" --from lead
"$AEM/aem" start --dir "$TEAM"
```

Confirm that the new lead received its startup command. Give the owner the printed session and lead window, including the exact attach command. Let that lead complete verification and handle further assignments.

## Verify the team

Compare the saved roster with the owner's request. Each member should have one window and matching pane IDs in `team.json` and `launch.json`. Inspect the panes for blocked logins, model errors and startup failures. Resolve outstanding issues before assigning work.

```sh
"$AEM/aem" mode live --dir "$TEAM" --from lead
"$AEM/aem" status --dir "$TEAM"
```

Check for recent rounds and ready members. To verify delivery, use a small read-only assignment for each member with a level it accepts, or check its first requested task.

```sh
"$AEM/aem" add "Report the names of the top-level folders" --kind code --level low --only m1 --dir "$TEAM" --from lead
```

Confirm the reports. Tell the owner where to talk to the lead, which members and models are active, what you changed and which checks remain open. Distinguish an idle pane from a verified round trip.
