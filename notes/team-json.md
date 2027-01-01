# team.json

One folder holds all of a team: `team.json`, the database, the loop's log and its lock. AEM keeps nothing anywhere else.
It finds the folder in this order: `--dir`, `$ENG_DIR`, then `.temp/eng-mgr` in the main checkout of the git repo you are in. All worktrees of a repo share that one.

Start from `team.example.json`. `aem init` makes the folder, with a `.gitignore` that keeps it out of git. `aem config FILE` checks the whole file, names each fault with its place, and takes it only when there is none. `aem config -` reads it from stdin, `aem config` prints the settings in use. After the first time, only the lead can change them.

| Field | Needed | What it is |
|---|---|---|
| `meta.project` | yes | The project's name |
| `meta.lead` | yes | Names that may add tasks, edit them and change the settings |
| `meta.repo` | no | The repo, for people who read the file |
| `meta.shell_gate` | for hosted commands | Argument list beginning with the absolute path of a trusted wrapper. The runner appends the requested command and arguments. Exit 126 signals refusal. |
| `meta.job_hosting` | no | Set to `true` to opt in to AEM background-work enforcement when a shell gate is configured. Defaults to `false`. |
| `meta.lead_panes.<name>` | no | The terminal pane of a lead, so that the lead's commands need no `--from`. In `live` mode, when a notice needs the lead and no `aem wait` is alive, the loop types one fixed line (`Run: ... eng.py notices ...`) into this pane when it is idle with an empty prompt, retrying after 5 minutes and then every 10 minutes. After 3 unread tries, or if the lead pane is gone, the dashboard shows it in red |
| `meta.lead_agents.<name>` | no | The assistant of this lead, one of the IDs that `members.<id>.agent` takes. Each lead has its own. Default: `claude` |
| `meta.lead_models.<name>` | no | A configured lead's launch model |
| `meta.model_defaults.<agent>` | no | A fallback launch model for each assistant ID |
| `meta.loop_pane` | no | The loop's pane, like `%7` |
| `meta.terminal` | no | The team's terminal: tmux or Zellij. See [Terminal](#terminal). Without it: tmux |
| `meta.tmux` | no | The older tmux setting: a server name (`tmux -L`) or the path of its socket. Without it: the default server. It cannot stand next to `meta.terminal` |
| `model_roles.<vendor>.<family>` | no | A team-specific seniority for a [model family](model-roles.md) |
| `levels` | yes | How hard a task can be, easy ones first |
| `kinds.<name>.level` | yes | The level of a task of this kind, when the lead gives none |
| `kinds.<name>.helper` | yes | Who judges its result: the lead or a model. `aem wait` names it |
| `kinds.look` | yes | AEM makes second looks of this kind. Their level is the level of the work, or its `--look-level` |
| `members.<id>` | yes | A fixed id, like `m1`. It never changes and nobody else gets it. Everything in the database hangs on it |
| `members.<id>.name` | unless model is set | Today's name. Change a hand-set name with `aem team apply` |
| `members.<id>.name_override` | no | A chosen name for a member with a model, instead of a generated one like `staff-2`. See [Model-based member roles](model-roles.md). Change it with `aem team apply` |
| `members.<id>.model` | no | A launch model ID. Enables [model-based names and ranks](model-roles.md) |
| `members.<id>.group` | yes | A group name. `--only` and `--never` take members and groups |
| `members.<id>.levels` | yes | The levels this member can do |
| `members.<id>.seniority` | no | One of `junior`, `senior`, `staff`, `srstaff`, `principal`, in ascending order |
| `members.<id>.pane` | no | A fallback: its pane, like `%7`, while no pane carries its sign. See "Which pane is whose" |
| `members.<id>.window` | no | The number its tmux window or Zellij tab should have. `aem team apply` moves it there. It also gives each window the member's name |
| `members.<id>.first` | no | true: while this member is free (not running, not out, quota left, not held), others leave ordinary tasks it can do to it. When no `first` member is free, any fitting member takes the task at once |
| `members.<id>.takes_first` | no | List of levels (from this member's `levels`) that go to this member while free, even when a `first` member is free. When it is busy or out, any fitting member takes them. A free member that can take such a level picks it before easier tasks |
| `members.<id>.rest_minutes` | no | Minutes this member rests after its task ends (`DONE`, `GO`, `RED`, `NOGO`, handed back). While resting, it gets no new task, counts as not free for `first`/`takes_first`, and is not reported to the lead as free. An answer to its own task and a reserved timed task still go through |
| `members.<id>.out` | no | Why this member gets nothing now, for example an empty quota. The loop leaves it alone |
| `members.<id>.agent` | no | The assistant of this member: the ID of a registered [adapter](assistants.md), such as `claude`, `codex` or `agy`. Default: `claude`, and writing it out changes nothing. An external assistant gets its own pane reader. Codex uses its pane reader when no `state` command is configured. See below for discovery, external state, and delivery. |
| `members.<id>.state` | no | For a tool other than Claude Code, a command as a list. It prints `STATE CONTEXT-TOKENS QUOTA-LEFT-IN-PERCENT [MODEL]`. The three fields in `idle 120000 45.5` are enough. Any remaining text is the model name, as in `idle 120000 45.5 Example Model (High)`. States are idle, busy, waiting and gone. `?` means unknown. `{pane}` in this and the next three commands is the member's pane, filled in by AEM |
| `members.<id>.send` | no | Optional command as a list to hand a job to this member. AEM passes the `next` line on stdin. Exit 0 means started; any other exit raises a NOW notice. See [refused lines](#refused-lines) |
| `members.<id>.answer_send` | no | A command as an argument list. Needs `send`. AEM passes one fixed line on stdin for answers, ended log waits, 2-minute reminders on running tasks, timed stops, timer prompts or context maintenance. Accept `next` without clearing first, plus `save`, `/clear`, `stop`, `later` and `end-wait` as supported by the assistant. Managed Codex and agy senders must also accept bare `/compact`. Without `answer_send` the lead gets a NOW notice for answers and ended waits. |
| `members.<id>.restart` | no | Optional command as a list to restart an external member (exit, then start again) when its context must be cleared while a timer or background command is still active. Default off |
| `members.<id>.context` | no | Token limit for context maintenance during work and before an unrelated handoff |
| `members.<id>.manage_context` | no | Set to `true` to checkpoint idle work and verify a reset before resuming. External members need `send` and a reset-verifying `answer_send`. See [idle context rotation](idle-rotation.md) and [compaction during a task wait](#compaction-during-a-task-wait). |
| `members.<id>.waits_ok` | no | Set to `true` to log frequent waits on a running task without alerting the lead. Compaction still applies. |
| `limits.lead_summary_minutes` | no | Minutes that routine notices are collected before one summary goes to the lead (default 30, minimum 1). See [What wakes the lead](reference.md#what-wakes-the-lead) |
| `limits.free_wait_minutes` | no | Minutes a free member without fitting work waits before the lead is told (default 5) |
| `limits.open_again_minutes` | no | Minutes between reminders to the lead about open decisions when otherwise quiet (default 30, minimum 1) |
| `limits.shell_wait_minutes` | no | Minutes a member may wait for its own background command, without `aem until`, an approved wait or a timer, before the lead is told (default 25, minimum 1, for example 10). A shorter task duration or an earlier due time still counts first |
| `limits.free_again_minutes` | no | Least minutes until a member that stays free is told again (default 20). It is told again only when the lead got a new option for it |
| `limits.prepare_minutes` | no | Minutes before a timed task (`--not-before`) to reserve a fitting member (2 to 5, default 5) |
| `limits.quiet` | no | Planned quiet time as `HH:MM-HH:MM` (may cross midnight). A free member without fitting work then waits for the summary |
| `limits.nogo_now` | no | Accepted for compatibility and ignored. Standalone and ordinary linked NOGO reports are urgent. Use `--escalate` on the task or report to make an intermediate NOGO urgent in an automatic review chain |
| `limits.cache_minutes.<group>` | no | Estimated cache lifetime in whole minutes. See [task wait estimates](#compaction-during-a-task-wait). For free-member cleanup, only Codex has a default (30 minutes). Groups under 10 minutes can start cleanup in the first free round. |
| `limits.idle_context.<group>` | no | Measured token threshold for context maintenance, and for idle warnings without `limits.idle_warning` (default 50000) |
| `limits.idle_warning.<group>` | no | Measured token threshold for [idle warnings](reference.md#large-idle-contexts) and the CACHE! badge only (default `limits.idle_context.<group>`). Does not change context maintenance |
| `limits.idle_context_percent.<group>` | no | Percentage used that qualifies for [idle warnings](reference.md#large-idle-contexts), independent of measured tokens (integer 1–100, default 30) |
| `machines.<name>.group` | no | Machines that share a limit |
| `limits.running_at_most.<priority>` | no | Tasks of this priority at once |
| `limits.machine_groups.<group>` | no | Machines of this group in use at once |
| `machines_db` | no | A database that several teams share for `take` and `free`, seen from the team's folder. All of them must use the same machine names. Each team's own limits count the machines of all |
| `queues` | no | Optional list of path patterns for `lockf` lock files. The loop watches for processes waiting on them without a child |
| `checks` | no | List of project checks. Each needs a `name` and a `run` argument list. Optional `every` and `timeout` values are in seconds and default to `60` and `10`. `enabled` defaults to `true`. See [Project checks](#project-checks) |

New settings can't drop anything that open work needs: the member of any open task, a name in `--only` or `--never`, a machine, a kind, a level. `aem team apply` may drop a member named only in `--never` of open tasks (the name is removed there). `machines_db` can't change while a machine is in use.

## Compaction during a task wait

In live mode, AEM can send `/compact` once per continuous task wait. Being idle on a running task is ordinary work and starts no wait. These do:

- **The member waits for the lead:** a `QUESTION`, or a `RED` without `--keep`. A `RED` verdict on a second look does not count. A task that the lead sets to `WAITS` counts too.
- **A timed or log wait:** `QUESTION "WAIT HH:MM ..."` or `until`.
- **`idle-ok` on a running task**, until its end time.
- **The screen waited:** AEM saw the member in the `waiting` state on a running task, for example at an approval prompt. The safe idle time after it belongs to the same wait until work goes on.

Native Claude Code members qualify automatically, unless they have their own `state` or `send` command. Codex and agy members need `"manage_context": true`, `send` and `answer_send`. This rule never sends `/compact` to a lead or a free member awaiting new work. The older [large-context rule](reference.md#automatic-context-maintenance) for native Claude Code still applies to ordinary idle work.

| Assistant | Estimated cache lifetime | Earliest attempt after continuous waiting |
|---|---:|---:|
| Claude Code | 60 min | 45 min |
| Codex | 30 min | 22 min 30 s |
| agy | 5 min | 3 min |

An agy member in a declared wait can also get a late `/compact`, after the estimated cache lifetime. Its next turn reads the whole context again anyway, and a smaller one is cheaper from then on. A declared wait is a `QUESTION`, a `RED`, a task set to `WAITS`, a timed wait or `until`. The late one is still sent once per wait, and only while the wait goes on and the member is safely idle. Other assistants get none after their cache lifetime.

These defaults estimate how long the cache stays warm. Providers may expire it earlier. Set `limits.cache_minutes.<group>` to override the estimate. AEM caps agy at 5 minutes even in a shared group. An earlier observed cache deadline takes precedence. AEM uses 75% of the resulting interval except for the 5-minute agy interval shown above.

Time in the `waiting` state counts toward the threshold. Before the cache deadline, AEM checks that the same wait is active and the session is idle with prior work and an empty input line. Busy panes, drafts, copy mode and approval dialogs block input. Answers, wake-ups and assignments take priority.

Members can [skip compaction for one wait](assistant-setup.md#when-a-member-waits-on-a-task). Automatic saves and clears stay deferred during that wait even with `--no-compact`. A handoff with `later` and [free-member cleanup](idle-rotation.md) follow their usual rules.

## Choosing a member

Set the priority and level of the work. Add a minimum seniority when the task needs one.

```sh
aem add "Review the plan" --kind design --level high --priority 2 --seniority staff --from lead
aem edit 1 --seniority senior --from lead
aem edit 1 --seniority "" --from lead
```

The last command removes the minimum. Omitting the option on an edit keeps the old value. A minimum requires a recorded rank at least that high, even with `--only` or a direct request. An unranked member can take work without a minimum and ties with juniors for ordering. The usual level, review, group, machine and availability checks still apply. A generated second look is a separate task with its own level and no minimum by default. Use `aem show` to see a task's minimum and `aem status` to see what an idle member lacks.

Among free eligible members, the first level in `levels` goes to the lowest rank and the last level goes to the highest rank. At intermediate levels and for ties, the existing `takes_first` and `first` settings decide. A single level uses the lowest rank first. A team with no ranks keeps its existing preferences. Reservations still take precedence. `--only` can leave a task waiting even when another qualified member is free.

An answer, repair or repeat review normally returns to the same member. An eligible peer observed free can claim the READY task immediately if the owner already has a running task of the same type (main or side) or a valid live assignment for other work. Pane activity alone still requires 15 minutes of continuous busy observations. A gap that resets the loop's awake time restarts that timer. Transfer requires an active loop with a heartbeat at most three minutes old and no machine lease on the returning task. Running work stays with its owner.
The loop takes new settings at its next round.

The file for `aem team plan` and `aem team apply` is a whole `team.json`: take `aem config`, change it, keep the ids. It can have one more field, `hands`: `{"m3": "m1"}` gives the open tasks of m3, which leaves, to m1.

## Project checks

`enabled` is a boolean that defaults to `true`. For a check with `"enabled": false`, the loop skips the check and ignores its busy reports when deciding which machines are available. Enabled checks remain visible in Timers alongside ordinary monitors.

The Plugins pane is limited to configured project check scripts. In layouts **B** and **C**, press `f` or `F` to focus it. Select a check and press Space to see its configuration, whether it is enabled, its status, its last and next run times, and its five most recent run summaries. The summaries persist across restarts. Enter does nothing on a check row. Ordinary log and command monitors appear only in Timers.

Configure only trusted commands and scripts. The loop executes the `run` argument list directly without a shell. The check runs unsandboxed with the loop’s OS permissions, receives state JSON on stdin, and can report `busy` and `tell` in JSON on stdout. [Project check example](reference.md#project-checks)

## Hosted commands

`aem team integrate` reports the team's hosted job setup.

- **Off** means `meta.shell_gate` is missing. Jobs and command monitors are disabled. Message schedules and log monitors still work.
- **Wrapper-only mode** means a gate is configured and `meta.job_hosting` is omitted or `false`. AEM submits jobs and command monitors through the wrapper, which can refuse either. A wrapper that only accepts its monitor command can continue serving that monitor. Background-work enforcement is off.
- **Opted in** means a gate is configured and the lead set `meta.job_hosting` to `true`. This enables background-work enforcement for eligible team sessions. The same wrapper still decides which commands may run.

As the lead, export the team's current settings with `aem config > team-settings.json`. Add `shell_gate` inside `meta`, for example `"shell_gate": ["/path/to/job-wrapper"]`, and apply the whole file with `aem config team-settings.json --from LEAD`. Any fixed wrapper arguments go after its absolute path. The runner appends the requested command and arguments. Run a small [test job](reference.md#hosted-jobs) that the team needs the wrapper to allow. Confirm it completes and its owner sees the result before setting `meta.job_hosting` to `true`. Apply the settings and run `aem team integrate --apply --from LEAD` to set up the assistant integrations. The integration command reports the configuration without running the wrapper.

Use a trusted synchronous wrapper owned by the team operator. It runs as the team user in the requested working directory with the team's environment. Check the allowed executable, arguments, working directory and any script passed to `/bin/sh` on every invocation. Keep allowed programs and scripts protected from untrusted writes. Wait for the command to finish, keep its children in the job's process group and return its exit status. Refuse anything outside the allowlist with exit 126. A shell that forwards unchecked commands would give members the team's full OS access.

Changing a script file after scheduling runs the current version through the wrapper and records a change indicator. The digest is informational. Inline scripts are stored with the request and visible in dashboard details. Existing project checks keep their separate configuration.

### Ticket monitor example

Copy [`examples/ticket_poll.py`](../examples/ticket_poll.py) to a local directory such as `/path/to/poller`. Keep the directory, wrapper, configuration, state, Python interpreter, and ticket CLI trusted and protected from untrusted writes. The wrapper accepts exactly `poll-tickets` from its own directory with Python `-I`. It prints a fixed `Ticket poll` refusal and exits 126 if the invocation fails these checks.

Put `ticket_config.json` beside the wrapper and fill in the absolute CLI path, project ID, and ticket prefix.

```json
{"cli": "/path/to/ticket-cli", "project": "sample", "prefix": "EX"}
```

The wrapper calls `CLI call tasks tm --cmd=list --type=issue --proj=sample --limit=1000` once per poll with a ten-second timeout. Each entry in the JSON `issues` list needs `id`, `project_id`, `status`, and an ISO timestamp in `updated_at`, such as `2025-01-01T00:00:00Z`. Times without an offset are treated as UTC. The wrapper rejects errors, malformed results, truncated lists and lists that reach the 1,000-issue limit.

The poll prints one line such as `Ticket poll EX-1 EX-2` for new, edited, or reopened issues that are currently non-closed. The IDs appear in numeric order. Unchanged issues and changes to closed issues are quiet. Failed polls print `Ticket poll failed` and exit nonzero.

The poller writes `tickets.state.json` beside the wrapper. It tracks the newest timestamp for each ID, including closed issues, and keeps timestamps for IDs absent from a list. An edit or reopening must advance the issue's timestamp to produce a notice. A fresh state reports all non-closed issues on the first successful poll. When upgrading, keep the state file. The first successful poll keeps its saved timestamps and drops the old append data without replaying it.

Set `meta.shell_gate` to `["/path/to/python3", "-I", "/path/to/poller/ticket_poll.py"]` in the local team settings and apply them as the lead with `aem config`. This wrapper is for the ticket monitor, so leave `meta.job_hosting` off. AEM uses the same setup rules for any filename. When upgrading, find the previous three monitors with `aem monitor list`, retire them with `aem monitor cancel ID`, and wait for any previous poll to exit. Register one command monitor so matching output wakes the lead for changes and failures.

```sh
aem monitor add --name ticket-poll --every 15s --cwd /path/to/poller --timeout 12s --wake-match 'Ticket poll' -- poll-tickets
```

Use `aem monitor pause ID` to suspend the monitor and `aem monitor resume ID` to resume it. To remove the setup, use `aem monitor cancel ID`, then remove `meta.shell_gate` from the local settings and apply the change with `aem config`.

## Terminal
A team lives in one terminal. All its leads, members and the loop are there, whichever assistants they use.

An existing team needs no change. Without `meta.terminal` AEM uses tmux, on the server in `meta.tmux` or on the default one. These are the explicit forms, each inside `meta`:

```json
{"terminal": {"adapter": "tmux", "socket": "example"}}
```

```json
{"terminal": {"adapter": "zellij", "session": "example"}}
```

- **tmux:** `socket` is optional. It takes a server name or a socket path, like `meta.tmux`.
- **Zellij:** `session` is required. It has up to 40 letters, digits or `._-`.
- `aem config` refuses other keys, and `meta.terminal` together with `meta.tmux`.
- Pane IDs look like `%7` in both. In Zellij that is terminal pane 7, the number in `ZELLIJ_PANE_ID`.
- AEM looks only at the configured terminal. It never falls back to the other one. A command from any other server or session needs `--from`.

Zellij has limits of its own. See [Zellij teams](start-team.md#zellij-teams).

## Which pane is whose
AEM looks it up each round. It never keeps the number.
- **Codex** requires exactly one pane carrying `ENG_MEMBER=<id>` in the team's terminal. A configured `pane` number cannot substitute for that identity. Missing or conflicting identities prevent delivery.
- **agy** can use an unclaimed configured `pane` number or one pane carrying `ENG_MEMBER=<id>` in the team's terminal. Conflicting identities prevent delivery.
- **Claude Code:** the session whose name is the member's `name`, from `~/.claude/sessions/*.json`. Such a member needs no other field. The loop also reads the state, the context and the end of the cache from the session's files.
- **Any other tool:** start it with `ENG_MEMBER=<id>`, for example `ENG_MEMBER=m4 mytool`. AEM reads the variables of the pane's programs with `ps -E` (macOS). A shell of the system hides its own, the tool below it doesn't.
- **Two panes have the sign, or none has it:** AEM types nothing there and tells the lead after 2 minutes.
- **`pane`** counts only when nobody has the sign. For `ENG_MEMBER` it stops counting once the member had the variable. `aem config` and `aem team apply` make it count again.
- A restart of the tmux server or the Zellij session stops delivery to agy members and members found by number until the server is confirmed again.

### Codex members

Start Codex with `ENG_MEMBER` set to its fixed member ID. In `aem status --json`, the member's entry under `states` includes `agent` set to `codex`. When visible, the footer supplies `model` and `context_left` (a percentage from 0 to 100). The percentage supplies neither a token count nor a quota. An explicit `state` command retains its existing status, token and quota reporting.

Configure `send` for new work and `answer_send` for answers and reminders. The loop checks identity and an idle composer again before delivery. Drafts, approval prompts, copy mode, busy or unreadable screens block delivery. Without a matching command the loop leaves delivery to the lead. Only the configured sender delivers input. AEM never renames the session and leaves context management to Codex unless `manage_context` is enabled.

### agy members

Set `"agent": "agy"` and configure the member's `pane` or launch it with `ENG_MEMBER` set to its fixed member ID. The loop reads the foreground agy pane. The dashboard and `aem status` show the displayed model when available. Member details and text status also show the reasoning effort when the footer includes it.

AEM reads the model and, when available, reasoning effort from agy's default footer without a plugin. A custom [`statusLine` command](https://antigravity.google/docs/cli/statusline/) can replace that footer. To keep the built-in footer above the custom line, set `stack_with_default` to `true` in the existing `statusLine` object. AEM needs a recognized idle prompt to send work and never infers the model or readiness from earlier `/model` commands or prose.

An optional external `state` command uses the same format as other external members. Its model takes precedence over the footer. If the command omits the model or reports `?`, AEM uses the footer model. AEM shows the footer's effort only for a matching model. Both the command and the pane must report idle before delivery.

For guarded delivery, `send` and `answer_send` can both use `python3 eng/type_line.py --dir TEAM_DIR --from m1 --prompt '>'` as an argument list. Use the actual team directory and member ID. The commands accept fixed lines and check the pinned pane identity and empty prompt. Use `send` for new work and `answer_send` for follow-ups. Without the matching sender, delivery stays manual. The member manages its own context unless `manage_context` is enabled.

This agy member keeps its own `state` command and gets `/compact` in its waits. All five settings are needed:

```json
"m1": {
  "agent": "agy",
  "manage_context": true,
  "state": ["python3", "/path/to/state.py", "m1"],
  "send": ["python3", "eng/type_line.py", "--dir", "TEAM_DIR", "--from", "m1", "--prompt", ">"],
  "answer_send": ["python3", "eng/type_line.py", "--dir", "TEAM_DIR", "--from", "m1", "--prompt", ">"]
}
```

The `state` command must report the context tokens. With `?` or `0` AEM cannot tell that there is something to compact, unless the pane shows it. `manage_context` also turns on [idle context rotation](idle-rotation.md).

You can add the settings during a declared wait. The wait stays protected, and its end still wakes the member. Without `agent`, AEM does not know that the member is agy and sends no `/compact`. `aem config`, `aem team plan` and `aem team apply` print a note when `manage_context` is set without it. During a wait with a large context, `aem status` names the missing settings.

## Refused lines

AEM's own senders, `eng/type_line.py` and `eng/agents/codex_input.py`, end with this line when they refused before Enter:

```
AEM sender: no Enter was sent
```

Then AEM tries `next`, `stop`, `later` and `end-wait` again each round, while the member is idle and the line is still wanted. This needs all of the following:

- the command is `python3` followed by the sender of the AEM that runs the loop, without a wrapper
- it exits with 2, 3 or 4
- the statement is its last line of output

Any other failure is not repeated, because Enter may have been pressed. This includes each failure of your own commands and wrappers, whatever their exit or output.

The lead gets one NOW notice per line. Until the line arrives or is no longer needed, `aem status` shows it. `aem notices` shows it too when there is nothing new.

Timed wakes, side tasks during a wait and `/compact` are tried again after exit 2, as before. Saves, clears and restarts are not repeated after a refusal.
