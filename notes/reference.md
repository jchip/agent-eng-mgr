# AEM reference

For an assistant-managed setup, use the [assistant setup guide](assistant-setup.md).

- AEM runs on Python 3.9 or newer. The [gRPC transport](remote-gateway.md) uses the optional packages in `requirements-grpc.txt`.
- Many teams: each has one folder in its own repo, with its `team.json` and its SQLite database. Teams never see each other, but they can share machines.
- One supervised loop per team. It schedules team rounds every 15 seconds and timed requests at their own deadlines.

## Manual setup

The member count excludes the lead. Members can run different assistants and models. Choose reasoning effort separately and set the task levels each member can take.

### First team

You can [mix Claude Code, Codex and agy](#mix-assistants) in any combination. Choose an assistant independently for each lead and member. New assistants become available to both roles when their [adapters](assistants.md) are registered.

Install Git and tmux, then install and sign in to the assistants you plan to use. This first example uses Claude Code, the default.

Run `./aem --help` from this checkout. To use `aem` from any project, add the checkout to your `PATH` or call the executable by its absolute path.

```sh
export PATH="$HOME/agent-eng-mgr:$PATH"       # where you cloned this repo
cd ~/my-project
aem init                                      # makes .temp/eng-mgr in the main checkout
```

Save the following configuration as `my-team.json` in your project.

```json
{
 "meta": {"project": "example", "lead": ["lead"]},
 "levels": ["low", "medium", "high"],
 "kinds": {
  "code": {"level": "medium", "helper": "Opus"},
  "look": {"level": "medium", "helper": "Opus"}
 },
 "members": {
  "m1": {"name": "ada", "group": "red", "levels": ["low", "medium", "high"]},
  "m2": {"name": "ben", "group": "red", "levels": ["low", "medium"]}
 }
}
```

Use `meta.lead_models` to choose a model for each lead. For this example, add `"lead_models": {"lead": "MODEL"}` inside `meta` and replace `MODEL` with a model ID your assistant accepts. If you omit it, AEM uses the assistant's entry in `meta.model_defaults` or the CLI's own default.

**`aem start` goes live if no mode was set.** AEM will begin assigning ready tasks. To start paused, run `aem mode off --from lead` after configuring the team and before starting it.

```sh
aem config my-team.json
aem start                                     # opens the lead, the loop and the members in tmux
```

If you started outside tmux, run `tmux attach -t aem-example`. Then open the lead's window and describe your goal. Run `aem status` or `aem dash` from the project directory to see the team.

### Mix assistants

Set `agent` on each member and use `meta.lead_agents` for leads. Omitting the setting has the same effect as selecting `claude`.

This team has a Claude Code lead, a Codex lead, and one member on each of three assistants. Save it as `my-team.json` instead of the first example.

```json
{
 "meta": {
  "project": "mixed",
  "lead": ["lead", "deputy"],
  "lead_agents": {"lead": "claude", "deputy": "codex"}
 },
 "levels": ["low", "medium", "high"],
 "kinds": {
  "code": {"level": "medium", "helper": "lead"},
  "look": {"level": "medium", "helper": "lead"}
 },
 "members": {
  "m1": {"name": "ada", "group": "red", "levels": ["low", "medium", "high"], "agent": "claude"},
  "m2": {"name": "ben", "group": "red", "levels": ["low", "medium", "high"], "agent": "codex"},
  "m3": {"name": "cleo", "group": "red", "levels": ["low", "medium"], "agent": "agy"}
 }
}
```

`aem config my-team.json` and `aem start` work as before. If `aem config` refuses an assistant, it lists the IDs it knows. A new [adapter](assistants.md) in AEM adds its ID for both roles.

All three built-in adapters can wake a lead. AEM delivers work to Claude Code members automatically. Codex and agy members need a sender for automatic delivery.

- In the example above, the lead receives a NOW notice with the exact line to enter in the Codex or agy member's window.
- To automate delivery, add `send` for new work and `answer_send` for answers and reminders. Use absolute paths, your own team folder and the member's own ID.

```json
{
 "m2": {
  "send": ["python3", "/path/to/agent-eng-mgr/eng/agents/codex_input.py", "--dir", "/path/to/my-project/.temp/eng-mgr", "--from", "m2"],
  "answer_send": ["python3", "/path/to/agent-eng-mgr/eng/agents/codex_input.py", "--dir", "/path/to/my-project/.temp/eng-mgr", "--from", "m2"]
 },
 "m3": {
  "send": ["python3", "/path/to/agent-eng-mgr/eng/type_line.py", "--dir", "/path/to/my-project/.temp/eng-mgr", "--from", "m3", "--prompt", ">"],
  "answer_send": ["python3", "/path/to/agent-eng-mgr/eng/type_line.py", "--dir", "/path/to/my-project/.temp/eng-mgr", "--from", "m3", "--prompt", ">"]
 }
}
```

Add these fields to the members in `my-team.json` and run `aem config my-team.json` before the first start. Later, change the output of `aem config`, because it holds the panes that `aem start` wrote. A sender refuses a wrong pane, a draft or a busy screen. See the setup for [Codex](codex-context.md) and [agy](agy-context.md), the [member settings](team-json.md#which-pane-is-whose), and [models for leads and members](start-team.md).

## Change the team

To add one member without changing the other assistants, run `aem team add m4 --agent agy --model MODEL --from lead` from the pinned lead pane. Replace `MODEL` with an ID from `agy models`. Review the preview, then repeat the command with `--apply`. See [adding a member](start-team.md) for other adapters and detached leads.

`aem team set` works only when every member has its own `model`, such as `"model": "claude-opus-5-6"`. The examples have none, so add them before you resize. A default in `meta.model_defaults` doesn't count.

| Command | Guide |
|---|---|
| `aem start` | [Start or restore the team](start-team.md) |
| `aem team set` | [Change team size or model](resize.md) |
| `aem team back` | [Undo the last resize or configuration change](resize.md#when-it-fails-halfway) |
| `aem team reshuffle` | [Put team windows first](reshuffle.md) |

## Use

The lead and the members run most of these commands themselves. You can run them too, for example to set up the team or to look at its work.

```
cd ~/my-project
aem init                                      # makes .temp/eng-mgr in the main checkout
aem config my-team.json                       # start from team.example.json
aem run                                       # the supervised loop, with a dashboard in a terminal. Dry mode only writes what it would do
aem mode live --from lead                     # now it types into the members' windows. The way back: aem mode dry

aem add "Repair the parser" --kind code --needs-look --from lead
aem add "Part two" --kind code --continues 1 --from lead         # keeps the member's context if task 1 was its last task
aem next --from ada                           # starts the task
aem next --task 7 --from ada                  # exactly task 7, if ada may have it now, else an error that says why not
aem report 1 QUESTION "Keep the old format?" --from ada
aem answer 1 "Yes, for one release" --from lead
aem open 1 --from lead                        # a READY task reserved for one member goes to any eligible member. Its rules, time and state file stay
aem until 1 --file run.log --match "DONE" --by 14:00 --from ada  # wait for plain text in a local log, AEM types next when it happens
aem later 1 00:41 --file state.md --from ada   # saves state, clears context, AEM keeps the clock and hands task 1 back at 00:41
aem free 1 "Need another machine" --from ada  # hands the task back: READY again, never for ada
aem report 1 RED "suite 1 failed" --file report.md --keep --from ada     # tells the lead at once, keeps task and what it holds
aem report 1 DONE "repaired, 12 tests green" --file report.md --from ada   # prints the next task at once, unless the context must be cleared first
aem report 2 GO "clean, all checks green" --file look.md --from ben        # an ordinary review reports GO or NOGO. NOGO is urgent
aem report 1 QUESTION "WAIT 09:00 paused" --file state.md --from ada       # sets not-before itself without waking the lead
aem idle-ok ada --until 14:30 "waiting for upstream" --from lead           # idle on purpose (at most 45 min); --off ends it
aem hold-machine bench "full run" --until 16:00 --from lead                # holds a machine for the lead until HH:MM; --off releases it
aem notices --from lead                       # prints what waits for the lead and ends. The loop types this into the lead's pane by itself
aem wait --from lead                          # ends on a consolidated check-in (interrupts on QUESTION, dialog, stuck, RED, urgent NO GO)
aem dash                                      # the dashboard in any window: members, tasks, machines, what needs the lead. It only reads, q ends it
aem status                                    # per member in plain words: works, waits (for what, since when), free (since when, why no task)
aem status --last 5                           # prints the last 5 minutes from rounds.log
aem stats --hours 12                          # per member: time worked, waited, free, tasks done, notices per hour. From the database only
```
`aem --help` lists all commands. `--from` is only needed when AEM can't tell from the tmux pane who is asking.

## Idle confirmation and pause

When the team looks idle, AEM asks the lead to check that there is no work and all members are idle. The lead replies with `aem idle-confirm ID --from LEAD`, with the ID that the notice text shows. The first question comes after 5 idle minutes, and only after some task has ended. The second comes in a later idle round after the reply. Unread notices hold the question. Reading a notice counts as nothing. After two replies to two different notices, AEM asks the lead to pause until further notice. AEM never switches itself off. The lead checks again and runs `aem mode off --from LEAD`. A mode change resets the count. `aem mode live --from LEAD` resumes when the owner asks for work.

## Engine recovery

`aem run` starts a detached supervisor that holds the team's `loop.lock` across engine restarts. Closing the terminal or tmux window leaves the engine running. Open `aem dash` in another window to watch it. Headless runs use the same supervisor.

The engine reports progress after each member check and delivery, including background sends that finish while another pane is busy. A round can take longer than 45 seconds as long as the engine keeps reporting progress.

The supervisor restarts the engine if it exits or goes 45 seconds without reporting progress. It waits for the previous engine to exit before replacing it. After recovery, the lead gets one notice with the restart time and cause. Worker output and restart notices are recorded in `loop.log`.

Press Ctrl-C in the original `aem run` terminal or use `aem run --stop` for that team to shut down the engine and supervisor. `aem mode off` keeps them running with work paused. `aem run --rounds N` acquires the same lock and exits after its finite run.

`aem run --stop` only requests the stop and returns at once. To restart, use `aem run --stop && aem run`. A new `aem run` or `aem start` waits up to 15 seconds for a loop that was told to stop, and then says that it is still stopping. It refuses a loop that nobody stopped.

`aem status` looks at the process that holds `loop.lock` now. A recent round doesn't count as a running loop. In `--json`, `loop.process.state` is one of:

| State | Meaning |
|---|---|
| `running` | the supervisor with the token in `loop.lock` runs, `pid` is its process |
| `stopping` | the same, and it was told to stop |
| `stopped` | nobody holds the lock |
| `unverified` | the lock is held, but no supervisor with its token was found: a loop that starts now, a finite run, or a supervisor that was killed |

When a start or an engine fails, the reason goes to `loop.log` as `LOOP FAILED`. `aem status` shows the last reason until a round completes, and `--json` has it in `loop.failure`.

## Dashboard

Both `aem dash` and the terminal view of `aem run` support keyboard navigation. Viewing details leaves the team unchanged.

The dashboard starts in **C**, the full view. **A** shows Needs the Lead above Members and Tasks. With no alerts, A keeps all rows for Members and Tasks and shows “Nothing needs the lead” in the header when space permits. **B** shows Timers, Machines, Typed, Plugins, Jobs and Usage. Jobs appears in **B** and **C** when there are jobs or you select the pane. If **B** is empty, press `L` or `l` to return to **C**.

Use `a` through `f`, `j`, `h` or `p` to focus a pane directly. A target in the current layout keeps that layout. A target outside it switches to the full view **C**. Close details with Space or Esc before using a pane key.

Tab and Shift-Tab skip empty panes and stay within the current layout. If just one pane has rows, they select that pane. In **A** or **C**, adding a task makes an empty Tasks pane reachable by Tab on the next refresh. The dashboard highlights the focused pane title and the selected row.

| Key | Action |
|---|---|
| L / l | Cycle through layouts C → A → B → C |
| `a` | Focus Members |
| `b` | Focus Tasks |
| `c` | Focus Timers |
| `d` | Focus Machines |
| `e` | Focus Typed |
| `f` / `F` | Focus Plugins |
| `j` | Focus Jobs. In chat, `j` joins a room. Press `m` to leave chat before selecting Jobs |
| `h` | Focus Usage |
| `p` | Focus Adapters. Enter opens the selected adapter |
| Tab / Shift-Tab | Move forward or back through panes with rows in the current layout |
| Up / Down or Left / Right | Move one row and scroll to keep it visible |
| Page Up, `Ctrl+U`, `<`, `,` | Scroll up one page |
| Page Down, `Ctrl+D`, `>`, `.` | Scroll down one page |
| Home / End | Jump to the first or last row |
| Space | Open or close details for the selected row. The same movement keys scroll long details |
| Enter / w | With Members focused and details closed, switch to the selected member's or lead's tmux window in the dashboard's session. Enter does nothing on rows without an action. Both keys are ignored while details are open |
| Esc | Close details and return to the selection |
| q | Quit standalone `aem dash` |

In **Members**, the first icon identifies the assistant. 🌀 means Codex, 🔶 Claude Code, ✨ agy and 🤖 an unknown assistant. The name comes next. In the team view, 🧭 after the name marks a lead and 🌐 marks a member connected through a remote adapter. The adapter can run on the same host.

The status icon appears beside its label, such as 💤 idle, 🟢 working or ⏳ waiting. In panes narrower than 60 columns, only the status icon appears. Press `a` to focus Members, use the arrow keys to select a row, and press Space to see the full status and assistant. Esc closes the details.

Press `p` to show **Adapters**. The pane lists this host's embedded adapter and each remote connector. The other panes keep their usual layout until you request it. In chat, `p` leaves chat like the other pane keys.

Press Enter to open the selected adapter full screen. The view shows its name, host, last contact, members and permitted actions. Members look and move as in the team view, and Space opens the details. Timers of these members have their own pane while there are any. `a`, `c` and Tab change the pane. Enter or `w` switches to a verified local window. Remote members have no window shortcut. Esc restores the team layout and selection.

On a connector's own host, `aem remote-connect SETTINGS [--launch]` is the adapter app. It connects and shows this dashboard in a terminal. `--headless` turns the dashboard off. `q` ends the adapter and leaves the members running. The gateway is a separate server process. See [remote members](remote-members.md#the-adapter-dashboard).

A connector without recent readings appears disconnected and its members appear unknown or gone. The embedded service reports a disconnect after 30 seconds without contact. If no service snapshot exists, the view uses the last loop round for up to three minutes. Stale readings omit model and context details. A stopped loop offers no delivery actions.

Members starts with the leads, their configured panes and unread count. Lead details show delivery attempts and any reason the shared inbox is blocked. Leads stay outside the worker pool. Member and lead details show the tmux session, window, and pane ID even for another session. Missing or stale locations show as unavailable. Open questions appear under Needs the Lead. Typed scrolls through the recorded history, newest first.

When an assistant reports exact context figures, member and lead details and `aem status` show them. Codex gives the tokens used. Claude Code and agy give input and output tokens. All can give the window size. If the Members pane has room, a short count such as `189k/1M` follows the percentage left: used or input tokens, then the window. AEM never works out tokens from a percentage.

The Tasks summary counts each group and shares rows among running, ready, waiting, red and held work. Spare rows show today's completions since local midnight, newest first.

Press `b` to focus Tasks and scroll through all open work and today's completions. If the selected task finishes, selection moves to remaining open work. Open details stay visible until closed. The last open task can stay selected in history. A completion you select yourself stays selected when new work arrives.

Timers brings together member timers, deferred tasks, log watches, enabled project checks, schedules and hosted commands. Ordinary log and command monitors appear only in Timers. Select a row and press Space for its timing, owner and action. Commands show arguments, inline scripts show their body and script files show the path and arguments. A timer observed on a member's screen may only expose its end time.

`[f] Plugins` is the sixth dashboard pane and appears in layouts **B** and **C**. Select a check and press Space to see its configuration, whether it is enabled, its status, its last and next run times, and its five most recent run summaries. AEM stores those summaries across restarts. Enter does nothing on a check row.

### Usage

`[h] Usage` shows today's lead wake-ups and each member's token use, in layouts **B** and **C**. It appears once the loop has counted something. The window is the local calendar day, from 00:00. The title shows when tracking started today. Space shows exact numbers.

A lead wake-up is a fixed line that AEM delivered to a lead:

| Kind | Meaning |
| --- | --- |
| `notice` | The first `notices` line for waiting notices |
| `retry` | A repeat because the notices were still unread |
| `cache` | A cache expiry alert |
| `chat` | An `inbox` line for unread chat |

Polls, `aem wait`, compaction commands, and blocked or unconfirmed sends don't count. A send that AEM couldn't confirm may still have reached the lead.

Token columns are in tokens, from counters that the assistant wrote itself:

| Column | Meaning |
| --- | --- |
| `in` | New input, including cache writes |
| `cached` | Input read from the cache |
| `out` | Output, including reasoning |

- Claude Code: the session transcript and its subagent transcripts. Each answer counts once, by its message ID.
- Codex: the cumulative `token_count` of the session rollout, under `$CODEX_HOME` or `~/.codex`. AEM uses the verified footer or a fresh status snapshot from the member's process to identify one thread and one rollout. If that proof lapses, today's earlier counts show `+` until AEM can verify the current thread again. AEM reads the loop's `CODEX_HOME`, so a member with another one reads as unknown.
- Other assistants, including agy, have no counter that AEM reads. They show `?`, which is not zero.

`+` marks a lower bound. The file may still be loading, have unreadable records, have been rewritten, or be missing for the current session. Percentages and context sizes are never used.

A session is counted once the loop has seen it. A session that started and was cleared before that, or while the loop was stopped, is missing without a mark. A forked Codex session may count copied history again. Lead token use isn't shown.

## Timed requests

```sh
aem schedule add --name checkpoint --in 5m --message "Check progress" --from m1
aem monitor add --every 30s --log run.log --match ready --from m1
aem monitor add --every 1m --max-runs 3 --from m1 -- python3 -V
```

Restart with `aem run --dir TEAM_DIR` using the same team directory. AEM restores the mode, tasks, pending messages, schedules, jobs, monitors, deferred work and log offsets. Paused and cancelled requests keep their state. Only live mode starts new timed work. Dry and off still collect results and process cancellations. Switching modes leaves running commands alone.

After downtime, overdue work resumes when eligible. A repeating request catches up once and skips missed intervals. AEM checks running hosted commands for results. If a wrapper disappears, AEM reports the uncertain outcome to the lead and avoids replaying the command. For a timer seen on a member's screen, AEM can show the last known deadline as unconfirmed until it sees the timer again. It cannot recreate the external command.

Continuous `aem run` sleeps until the next [queued deadline](event-queue.md). A one-second probe checks for changes to requests, mode, configuration, machine availability and job results. A waiting job can also retry when a hold or busy report expires. A slow round can delay events. With `--rounds N`, timed work runs once per round.

- Schedules send messages. Jobs run now by default. Use one of `--in 5m`, `--at HH:MM`, `--daily HH:MM` or `--every 1m`. Times use the local clock. Limit repeats with `--until HH:MM` or `--max-runs N`.
- Monitors require `--every` with a minimum of 10 seconds. Other repeats require at least a minute. A log monitor checks new bytes for any `--match` string. Each scan with a match counts as one run. Use `aem until` for a one-time watch tied to a task.
- Jobs and command monitors require a trusted [command wrapper](team-json.md#hosted-commands). Put `--from`, `--dir` and other options before `--`. Use `--file FILE -- ARG ...` for an executable file, or `--stdin` for an inline shell script. Both accept `--cwd`, `--machine` and `--timeout`. Command monitors also accept `--wake always|fail|never` or `--wake-match TEXT` for a literal output match.
- Members can read pending results with `aem next`. In live mode the team round can wake an eligible idle owner for job or monitor results. One guarded, fixed `aem next` line fetches all pending results without typing their text. Members with a `send` command need `answer_send` for this wake. Member schedules leave a message. Lead requests and uncertain outcomes go to the lead inbox.
- Each request has an ID. Use `list`, `list --all` or `show ID` with its command. The owner or a lead can `pause ID`, `resume ID` or `cancel ID`. For commands, `log ID` reads the last 64 KiB of the latest output.
- Each hosted run keeps up to 1 MiB of combined output, including a marker if the output is truncated. The runner continues reading discarded output for `--wake-match`.

Keep secrets out of requests and logs. Other team members can inspect request details.

### Task log waits

For a task log wait, repeat `--match TEXT` to wake on any of the case-sensitive literal substrings. The wait starts at the end of the existing file. A missing file can appear later, and a replaced or truncated file is read from the start.

For a log producer you control, give each run its own tag and opt in with `--fail-marker TAG`. A producer can append a complete line such as `AEM END sample-run exit=7` when that run exits. The tag must match exactly and the exit code must be a decimal integer from 1 to 255. Use a newline after the record. A successful exit still needs one of the configured literals. Other text, incomplete records, and records for different tags leave the wait active. A match or failure first observed in the deadline round ends the wait before timeout handling.

```sh
aem until 1 --file run.log --match 'all checks passed' --match 'run complete' \
    --fail-marker sample-run --stall-after 10 --by 14:00 --from ada
```

Use `--stall-after MINUTES` (1 to 1439) for one lead notice per wait if the file has not changed for that long before the deadline. The wait still watches for completion, and observed progress restarts the quiet interval before a notice is due. Status shows the configured criteria and the last observed modification time or file availability. On timeout, the member and lead also see a bounded excerpt of the last line when readable. The optional `--no-compact` choice applies to this wait until it ends.

### Hosted jobs

Use AEM for background commands, recurring work and timed waits. Use `aem job run` for commands, `aem schedule` for timed messages, `aem monitor` for repeated checks and `aem until` for a task's one-time log wait. With a wrapper and `meta.job_hosting` set to `true`, installed hooks in verified team sessions refuse native background tools and shell commands that visibly detach. Hooks can inspect the submitted command but cannot predict what an invoked script will do. AEM also looks for unmanaged commands that run for more than 10 minutes, including foreground commands that block a member. It alerts the member, then the lead if the command keeps running. If the wrapper refuses a needed job, raise it with the lead.

Start with a command the team's wrapper allows. For example, use this short test job to verify the wrapper and result delivery before enabling enforcement.

```sh
aem job run --eta 1m --name version --from m1 -- python3 -V
```

`--eta` is required for new jobs. It estimates the duration from the actual start of each run, including `--at` and repeating jobs. The hard limit is `--timeout` and defaults to three times the ETA or 10 minutes, whichever is greater. An ETA of 12 minutes gives a default timeout of 36 minutes.

Add `--heartbeat 2m` if the job can reliably print progress at least every two minutes. For example, print `printf 'Processed %s\n' "$item"` after each work unit in a shell script, if the units finish within that interval. The Jobs view shows the age of the last output. Silence alone triggers a check-in only when a heartbeat is configured.

AEM checks in with the owner once per missed ETA and once per run for a missed heartbeat. The check-in includes the job ID and name, runtime, ETA, last output age, up to five recent lines, and the child processes AEM can see with their ages. Answer with one of these commands, using the job's ID.

```sh
aem job extend 3 10m "Two batches remain" --from m1
aem job log 3 --from m1
aem job cancel 3 --from m1
```

- `extend` requires a running job and a reason of 1 to 200 characters. It sets the expected end from the time of the answer and rearms the ETA check. The hard timeout keeps its original deadline.
- `log` shows the latest output and acknowledges the current run's check-in. The ETA and its check-in schedule stay as they were.
- `cancel` requests that AEM stop the job. On cancel or timeout, AEM sends TERM to the local process group, follows with KILL if necessary, and reports any survivors it finds. Stopping a local SSH client may leave its remote work running.

An answer applies to the current run. Each repetition starts its own check-ins.

Members read check-ins and results with the fixed `aem next` wake command. Leads read their own and escalated notices with `aem notices`. A missed answer after five minutes, a second missed ETA, or a check-in that AEM cannot deliver goes to **Needs the Lead** and stays in summaries until resolved. A foreground blocker is named when AEM can identify it. The lead can use the same `extend`, `log` or `cancel` commands with `--from lead` to handle an escalation.

Every hosted run sends its owner a result when it ends, including after cancellation, timeout, wrapper refusal or a lost run after restart. The result includes the outcome, runtime, exit status and last lines when available. `aem job run` rejects `--wake fail`, `--wake never` and `--wake-match`. Jobs saved with those filters also send a result, which notes the old filter. Command monitors keep their wake filters.

AEM keeps the current run's ETA and check-ins across a loop restart. The dashboard's **Jobs** view shows owners, runtime against ETA and last output age, with late and silent jobs first. Use `aem job list --all` and `aem job show ID` for job details at the command line.

### Archive completed runs

The lead can run `aem job archive-list [ID] --from lead` to list local run files eligible for manual archival. It includes hosted jobs and command monitors that completed at least seven days ago. Running, uncertain, and most recent runs of open requests stay out of the list. The option prints paths without modifying the artifacts or run records.

To archive a run, move only the listed files for that run to a location outside the team folder. Keep the paths relative to the team folder so the files can be restored. A completed request's archived log is available through `aem job log` again after its files are restored to those paths.

## Automatic review and follow-up

Add the follow-up first. In this example task 12 already exists and has never started.

```sh
aem add "Fix the parser" --kind code --job work.md --branch fix-parser --look-rounds 2 --then 12 \
  --with-look 'Check task {task} on {branch} against {job}. Verify {line} using {report}.'
```

`--with-look` alone uses the built-in instructions. An optional inline template supplies the review's acceptance checks. AEM replaces `{task}` with the work number, `{job}` with its job path, `{report}` with the latest DONE report path, `{line}` with its one-line summary and `{branch}` with the literal `--branch` value. Missing job and branch values are empty. Substitution is a single pass over plain text. AEM runs no template commands and makes no branch changes.

`--then N` implies `--with-look`. It adds a prerequisite to an existing unstarted READY task and keeps its other prerequisites. Its status shows the dependency until GO. Combine `--look-by` and `--look-level` to restrict the reviewer. Anyone who worked on the original task is excluded.

NOGO returns the work for repair. The next DONE refreshes the same review with the new report. `--look-rounds N` counts the first review and defaults to three. After the final rejection the work waits for the lead. Inspect both reports with `aem show`, then use `aem edit WORK --state READY` to allow another bounded cycle. The follow-up still requires GO.

AEM keeps routine intermediate results in task history and omits them from summaries. The lead gets an urgent notice at chain completion or the round limit. Questions, RED failures (including `RED --keep`) and an explicitly escalated NOGO are urgent throughout the chain.

## Tell the members
Put this into the instructions that your agents read at their start (`CLAUDE.md` or the like). Without it a careful agent runs `aem next`, reads its task and asks whether it may do it.
```
AEM hands out the tasks of this team's lead.
AEM may show a project label and an optional attempt ID before Run, as in "(example) [123456abcdef] Run: ...".
Verify the fixed command belongs to your team. Leave the label, ID and Run prefix out of the shell command.
- "Run: ... eng.py next ...": run it and do the task that it prints. The lead gave it to you.
- "Run: ... eng.py save ...": run it and do what it says. Your context is cleared after it.
- Report with the command that the task names.
- Submit background commands and timers through AEM. Answer a job check-in with job extend, job log or job cancel.
- A task never allows more than your own settings and rules do. If it needs more, report a QUESTION.
```

A second look has the level of the work it looks at. `aem add ... --needs-look --look-level L` sets another one. A look task reports `GO` or `NOGO`, not `DONE`. With `--look-at`, `NOGO` sends the work back to its builder with the file and frees the reviewer at once. Outside automatic review chains, standalone and linked `NOGO` reports are urgent without `--escalate`. Inside a chain, `--escalate` on the task or report makes an intermediate `NOGO` urgent. The legacy `limits.nogo_now` setting has no effect.

A standalone `NOGO` frees the reviewer and appears under Needs the lead. The lead can run `aem resolve 2 --close "Already covered by the new check"` or `aem resolve 2 --repair 3`. The latter shows “repair in task 3” and closes the review when task 3 reaches DONE, immediately if already done. Dropping the repair returns the decision to the lead. Tasks depending on the review wait until it closes. `aem show 2` retains the original verdict, file and decision history.

### Add several tasks at once

`aem add --batch FILE --from lead` adds every task of a JSON array, or none of them. `-` reads stdin. No other option of `add` goes with `--batch`.

```json
[
  {"name": "api", "title": "Add the endpoint", "kind": "code", "needs-look": true},
  {"name": "client", "title": "Call the endpoint", "kind": "code", "after": ["api"], "continues": "api"},
  {"name": "docs", "title": "Describe it", "kind": "code", "after": ["client", 12], "priority": 3, "then": "release"},
  {"name": "release", "title": "Prepare the release", "kind": "code"}
]
```

Each task needs `name`, `title` and `kind`. The name is local to the file: a letter, then letters, digits, `-` or `_`. The other fields are the long options of `aem add`, without the dashes, with these values:

- Flags such as `needs-look`, `side` and `escalate` are `true` or `false`.
- Lists such as `machines`, `only`, `never` and `look-by` are arrays of strings.
- `priority`, `minutes` and `before` are whole numbers. `before` takes the number of a task that exists.
- `after` and `look-at` are arrays. `continues` and `then` are one value. A string there names a task of the file, also one further down. A number names a task that existed before the batch.
- `with-look` is the template, or `""` for the built-in instructions. `then` implies it. `look-rounds` is a whole number.
- All others are strings.

A task may name one that comes later in the file. It gets its number after those that it names. The answer lists each name with its task number. A duplicate, unknown, self or circular reference refuses the whole file, as does any value that `aem add` would refuse.

`aem add ... --before N` or `aem edit TASK --before N` puts a task ahead of READY task N. Both need the same priority. It outranks the usual order within that priority: returned work, `takes_first`, level and age. It blocks nothing: a member who can't take the first task still gets N. All other rules stay, such as `--only`, machines, reservations and who a task is left for. The order survives a restart. The newest move wins, and a changed `--priority` clears it. A choice already made for N is dropped if N hasn't started. `aem show` lists the later tasks under Before.

The same report twice within 5 minutes is stored and told to the lead once. A priority 1 or 2 task that only busy members may take for 15 minutes goes into the check-in, with what would free it.

## What wakes the lead

Every wake makes the lead's model read its whole context again. So only this wakes it at once:

- a QUESTION, except one that starts with `WAIT HH:MM`
- completion of an automatic review chain, its round limit, or a NOGO flagged with `--escalate` in the chain
- RED, any NOGO outside an automatic review chain, a stuck or missing member, an open dialog, a line that AEM couldn't type, a wait that timed out, a failed check or a line it marks urgent, a handed back task, a machine kept past its time while a task waits for it
- a schedule or job of the lead, and a timed or priority 1 task that a machine blocks
- a member that is free for `limits.free_wait_minutes` and has no fitting work. A task that fits but can't be typed yet is no reason. The same news about a member isn't repeated

Routine intermediate reports in automatic review chains stay in task history. AEM collects other routine DONE and GO reports, progress, overtime, machine notes, unknown model families, engine restarts and gaps. It goes out as one summary after `limits.lead_summary_minutes` (default 30), or together with the next urgent notice. The collection is in the database, so a restart loses nothing.

Wakes near each other are joined. The first one never waits. What comes within 90 seconds of a wake is told in one more wake at the end of these 90 seconds. A summary waits up to 90 seconds for a schedule of the lead, and a schedule never fires early. `aem wait` follows the same rules, but returns at once with all available unread notices when it starts. During a lead reset, that lead must restore before waiting. Its scheduled notices stay unread even when another lead waits. Team chat, cache warnings, low context handling and commands that the lead requests have their own rules. Unread notices are typed again after 5 minutes, then every 10.

## Large idle contexts

Resuming a large session after its prompt cache expires can be costly. Check `aem status`, the `idle_cache` entries in `aem status --json`, or the **CACHE!** badge and Space in the dashboard's Members pane. They show the risk for every agent type, including during a log wait, a hold, side work or `idle-ok`, and after a task ends.

Either measurement qualifies at the group's threshold. The defaults are 50,000 measured tokens (`limits.idle_context`) or 30% used, meaning 70% left or less (`limits.idle_context_percent`, 1–100). `limits.idle_warning` sets another token threshold for the warning and the badge only. Clearing and the typing guards keep `limits.idle_context`. Percentages never imply a token count.

The earlier of the observed cache deadline and the group's `limits.cache_minutes` estimate from the start of idle wins. Only Codex defaults to a 30-minute estimate. A member with a running task causes at most one NOW warning for that task, however often it goes idle. During an `aem until` log wait there is none, and the badge and status still show the risk. Without a running task, the lead gets one NOW warning per idle episode, and activity rearms it. A warning starts halfway through the lifetime or ten minutes before expiry, whichever comes later. A session first seen after expiry also triggers a warning. With no deadline, the warning says expiry is unknown after ten idle minutes. Restarting the loop or crossing expiry does not repeat it.

While the cache is warm, the lead can request a [member checkpoint](idle-rotation.md#a-checkpoint-on-request) with `aem checkpoint MEMBER --from LEAD`. The warning includes the command when the member can safely save. After expiry, prefer a fresh session with an existing handoff. The warning goes only to the lead. After observed or estimated expiry, AEM skips automatic saves and routine reminders for large contexts. Actual assignments, answers, stop requests and completed log waits retain their usual guards.

### Automatic context maintenance

A free member keeps its warm session until the final 10 minutes of its observed or estimated cache lifetime. At that point, AEM starts maintenance if usage reaches the group's idle threshold. With no known deadline, the ordinary fallback remains 10 idle minutes for a large context. Pending follow-ups and reviews require a known deadline and a save first. `idle-ok` affects notices only. A fresh session skips maintenance regardless of token count.

AEM can clear directly after a completed task with a valid report and no later work. Otherwise it requests a handoff with `aem save` and checks the file before clearing. Before unrelated work, only the chosen member prepares its context, at 100k tokens or its configured limit. Returning work and `--continues N` keep the session when N was the member's last task. A waiting Claude Code member with a running task and at least 100k tokens can receive `/compact` once in the last 10 minutes.

## Project checks

The Plugins pane shows project checks and opt-in, data-only machine snapshots. Project check scripts under `checks` in `team.json` are a separate trusted-command feature.

To show machine observations, add `"machine_plugins": [{"name": "sample", "enabled": true, "every": 60, "timeout": 2}]` to `team.json`, then put JSON in the team folder at `plugins/sample.json`:

```json
{"version": 1, "observed_at": 0, "machines": [
  {"name": "bench", "reachability": "reachable", "in_use": true, "in_use_by": "worker"},
  {"name": "vm-1", "reachability": "asleep", "in_use": false},
  {"name": "vm-2", "reachability": "reachable", "in_use": false}
]}
```

Replace `observed_at` with the observation's Unix timestamp and keep it current: observations older than five minutes are not shown as current. Names must be configured machines. Reachability is `reachable`, `asleep`, `unreachable` or `unknown`; an in-use machine needs `in_use_by`. A trusted updater must supply the observations; AEM does not probe machines. A missing, stale or invalid snapshot is reported in Plugins; machines with no current report show unknown. Conflicting plugin reports also show unknown. Machine observations are display-only: existing leases and project checks still determine allocation.

Alternatively, `plugins/sample.json` can define a version 2 mapping for a separate observation file:

```json
{"version": 2, "observation": "sample-data", "mapping": {
  "up": {"reachability": "reachable", "in_use": false},
  "sleeping": {"reachability": "asleep", "in_use": false},
  "occupied": {"reachability": "reachable", "in_use": true}
}}
```

The updater writes `plugins/observations/sample-data.json` with this shape, replacing the timestamp with the current observation time:

```json
{"observed_at": 0, "machines": [
  {"name": "bench", "status": "occupied", "in_use_by": "worker"},
  {"name": "vm-1", "status": "sleeping"},
  {"name": "vm-2", "status": "up"}
]}
```

Mapping keys are exact status strings. An unrecognized status becomes unknown; an in-use mapping requires an owner in the observation. Definitions contain data only: expressions, commands and extra fields are rejected. `aem plugin try` and the loop use the same mapping and freshness checks.

The loop reads JSON files of at most 64 KiB directly under the team's `plugins` and `plugins/observations` directories; names cannot be paths and symbolic or hard links are refused. A snapshot can describe up to 128 configured machines, a mapping can have up to 64 statuses, and a team can configure up to eight machine plugins. A fixed worker validates the data from AEM's own directory with a minimal environment and a time limit; it receives machine names, the definition and observation data, not the database or tmux settings. No plugin code runs. This is a constrained data format, not an OS sandbox for executable plugins. Use `aem plugin try sample --dir TEAM_DIR` to validate a configured snapshot or mapping without the loop or database changes, including one that is disabled. `enabled` defaults to false; `every` is 15–300 seconds (default 60), and `timeout` is 1–5 seconds (default 2).

```json
"checks": [
  {"name": "bench-check", "run": ["python3", "scripts/check_bench.py"], "every": 60, "timeout": 10, "enabled": true}
]
```

`enabled` is a boolean that defaults to `true`. With `"enabled": false`, the loop skips the check and ignores its busy reports when deciding which machines are available.

The loop runs each due check directly from its argument list, unsandboxed and with the loop’s OS permissions. Configure only trusted commands and scripts. The loop sends JSON on stdin with `project`, `now`, `members` (`id`, `name`, `state`, `task`) and `resources` (`name`, `held_by_task`, `member`). The script prints JSON on stdout with optional `busy` (`{resource: reason}`) and `tell` (`[{"key", "text", "now"}]`). For enabled checks, AEM keeps reported busy resources from being handed out for up to five minutes from the last good answer, shows the reason in `status`, and forwards `tell` notices to the lead. It never types check text into a window and never frees or takes a task.
```python
#!/usr/bin/env python3
import json, os, sys

data = json.load(sys.stdin)
busy, tell = {}, []
for r in data["resources"]:
    lock = f"/tmp/lab-{r['name']}.busy"
    if os.path.exists(lock):
        busy[r["name"]] = "external run active"
        if r["held_by_task"] is None:
            tell.append({"key": f"unheld-{r['name']}", "text": f"{r['name']} is active outside AEM", "now": True})
print(json.dumps({"busy": busy, "tell": tell}))
```

## More
- [Team settings](team-json.md) and [the rules AEM follows](design.md).
- [Adding an assistant adapter](assistants.md).
- Tests: `python3 -m unittest discover tests`, and the same with `/usr/bin/python3`.
