# Opt-in remote members in a private test team

A lead can attach multiple standalone remote adapters to a mixed team. AEM ships its Claude Code, Codex, and agy adapters and runs them in-process for local members. The standalone application uses those adapters for prestarted sessions. Each connection has a name, called a connector in the settings. It can use local pipes, SSH or gRPC over TLS.

Use this integration in a private test team. For connectors on other machines, see [Connect another machine over ssh](#connect-another-machine-over-ssh) or the optional [HTTPS and gRPC gateway](remote-gateway.md).

## Set up a private test

1. Use a temporary team, a private terminal server and a separate, owner-only connector home on a local disk. Give the connector home mode `0700`. Use absolute paths composed of letters, digits, underscores, dots, hyphens and slashes.
2. In a copy of the team's settings, leave local members unchanged. For each remote member, keep the usual name, group and levels. Set `"agent"` to `claude` (the default), `codex` or `agy`. Remove local pane, window, state, send, answer_send, restart and manage_context settings. Add this top-level field and install the complete settings with `aem config FILE --from LEAD --dir TEAM`.

```json
"remotes": {
  "box": {
    "host": "second",
    "members": {"m2": ["next", "inbox"]}
  },
  "spare": {
    "host": "third",
    "members": {"m3": ["next"]}
  }
}
```

3. Give each connector a separate home. For Claude Code, use a prestarted stand-in with its own private Claude messaging socket, session registration and transcript under that connector's home. In `members.json` there, bind exactly the configured member IDs to their actual process IDs and session IDs. Each process may appear once. The example values are illustrative.

```json
{"m2": {"pid": 1234, "session": "sample"}}
```

   For Codex and agy, see [Codex and agy sessions](#codex-and-agy-sessions).

4. Run `aem remote box HOME_FOLDER --from LEAD --dir TEAM` in one foreground terminal and repeat for each connector with its own name and home. Check the common dashboard for host, connector and presence. Use `aem status --json --dir TEAM` for session marks, states and pending actions under `remote`. Start the loop with `aem run --dir TEAM` and choose live mode only for the disposable test team when ready to exercise delivery. Use Ctrl-C to stop the connector. Restart with the same directory after a disconnect.
5. For a self-contained exercise with a simulated session, run `cd tests` and `python3 -m unittest test_multiple_remote_adapters test_remote_members test_remote_panes test_remote test_remote_fencing`. The tests create the private team, registration, socket and transcript. They require no assistant account.

## Add, remove or move a binding

- To add, start from the current complete team settings. Add the member if needed, prepare a separate connector home, and add one name under `remotes`. A member ID may belong to only one connector or the local adapters. Apply the file with `aem config FILE --from LEAD --dir TEAM`, then start the new connector. An overlapping configuration is rejected before the roster changes.
- To remove, take the connector's entry out of `remotes` and apply the complete settings with the same command. Keep any member with assigned work in the roster, or use the normal lead-driven task reassignment workflow. The removed connection ends automatically. Stop its foreground connector and revoke its dedicated SSH key if it used one.
- To move a member, remove it from the old connector and add it to the new one in the same settings file. Remove any empty connector entry, or restore local pane settings if the member is going local. After applying the file, update the affected connector homes' registrations and restart those connectors. Each connection must advertise exactly its configured members. Unchanged connectors and local adapters continue working.
- To rotate a connector's credentials, revoke its old restricted key and install a separate key bound to its intended connector name. Remove the binding to close the old live connection before restoring it. The `host` field is the host label shown in AEM. SSH authenticates the connection through the server's pinned host key and the connector's restricted client key.

A changed binding discards its earlier observation. A queued action is refused and an already claimed action is uncertain. AEM does not resend an uncertain action. Inspect the member session before acting manually.

## Codex and agy sessions

These sessions run in a terminal of the connector's machine. AEM's own guarded senders type the fixed line there. The central team gets only the state, model, token count and a session mark.

1. Choose a private folder for each session (mode `0700`). For Codex this is normally `HOME_FOLDER/m3`. For agy it must be `.temp/eng-mgr` in the project that agy works in, because its hooks write only there.
2. Start the session yourself in tmux, with `ENG_MEMBER` set to the member and `ENG_DIR` set to that folder. Use the same `HOME` as the connector. With `aem remote`, that is the connector home.
3. Let the session name its conversation. Codex needs a status line with `thread-id`, or AEM's status snapshot. agy needs AEM's status line and lifecycle hooks.
4. Add the session to `members.json`. `pid` is the assistant's own process. `folder` can be left out if it is `HOME_FOLDER/m3`.

```json
{"m3": {"agent": "codex", "pid": 1234, "session": "00000000-0000-4000-8000-000000000001", "pane": "%1",
        "terminal": {"adapter": "tmux", "socket": "/tmp/sample/tmux.sock"}}}
```

The connector writes a small `team.json` and `eng.db` into the session's folder. Only the local senders use them. It refuses a folder that belongs to another team or connector. agy writes its evidence only after this `team.json` exists. The first start can therefore stop with `bound session unavailable`. Start the connector again after agy's next status update.

Before each delivery, the connector checks the terminal server, pane, process and its start time, conversation, member and folder. A session that restarts, or gets a new conversation, needs a new entry.

| | Claude Code | Codex | agy |
| --- | --- | --- | --- |
| Actions | `next`, `inbox` | `next`, `inbox` | `next`, `inbox` |
| Channel | messaging socket | terminal | terminal |
| **Delivered** means | the transcript has the line | the composer submitted the line | agy reported a new model call, and its composer is empty |
| **Refused** means | nothing was sent | the sender states that it sent no Enter | the sender states that it sent no Enter |
| **Uncertain** means | anything else | anything else | anything else |

A refusal after typing can leave AEM's line in the composer as a draft. The next delivery is then refused until someone clears it.

### Before you bind agy

For agy, the terminal's answer to Enter proves nothing: the line can still be in the composer. The connector therefore waits up to 3 seconds for two things from the bound session: a `PreInvocation` event that is newer than the delivery, and an empty composer. Without both, the result is **uncertain**. Only this remote path asks for it. Local agy members work as before.

1. Install the agy lifecycle hooks for the connector's user first, as in [Status lines and lifecycle hooks](statusline.md). Without them each wake of this member is uncertain.
2. Update and restart the connector before you bind agy on the central team. The connector decides the result, and the messages did not change. An older connector would still report Enter as delivered.
3. Start with one agy member in a test team. Give it one task and check that no notice says `not confirmed`.
4. To go back, take the member out of `remotes`. Keep it in the roster while it has work.

An uncertain wake is never repeated, also not after a reconnect or restart. The lead gets a notice, and the task stays available to the member. Look at the session: if the line is still in the composer, a person submits or clears it. If the connector stops before the proof, the result is uncertain too.

## Connect another machine over ssh

The second machine dials out with its own `ssh` program. The central machine needs an ssh server that its owner already runs. AEM installs no server, opens no port and changes no ssh setting. This was tested on one machine only, so try it with a test team first.

```
second machine                                     central machine
aem remote-connect HOME_FOLDER  -- ssh, outbound ->  sshd -> aem remote-serve box
```

**On the second machine**

1. Install the same AEM version. Make an owner-only connector folder (mode `0700`) on a local disk. Put `members.json` there as above, with sessions of this user that already run.
2. Make a key only for this connection: `ssh-keygen -t ed25519 -f HOME_FOLDER/key`. It must work without a question, so give it no passphrase and keep the folder private.
3. Write the central machine's host key into `HOME_FOLDER/known_hosts`. Get it from the owner of that machine, not from the network.
4. Write `HOME_FOLDER/ssh.json`. Paths are absolute. `team` is the `project` of the central team, `port` is optional.

```json
{"host": "central.example", "user": "aem", "identity": "/home/sample/box/key",
 "known_hosts": "/home/sample/box/known_hosts", "team": "example", "connector": "box"}
```

**On the central machine**

5. Bind the members under `remotes`, as above.
6. Give each connector its own restricted key with a fixed command naming exactly that connector in `authorized_keys` for the account that owns the team folder. Give the corresponding connector the matching key and connector name. Removing a key blocks future logins for that key. Remove the binding to end access through an active connection as well.

```
restrict,command="python3 /path/to/eng/eng.py remote-serve box --dir /path/to/team" ssh-ed25519 AAAA... box
```

Run `aem remote-connect HOME_FOLDER` on the second machine to connect the adapter and open its dashboard.

| Run as | What you see | How to end it |
| --- | --- | --- |
| Interactive terminal | The [dashboard](#the-adapter-dashboard) opens automatically | `q` or Ctrl-C |
| `--headless` | The adapter runs without a dashboard, even in a terminal | Ctrl-C |
| Redirected input or output | The adapter runs headless automatically | Stop the service or press Ctrl-C |

Ending the adapter stops the connection only. The members keep running.

### Let the connector start the assistants

This is opt-in. Put `launch.json` in `HOME_FOLDER` instead of `members.json`. The names are the member names of the binding. `agent` is `claude` or `codex`, and `model` is optional.

```json
{"members": {"m1": {"agent": "claude", "model": "..."}, "m2": {"agent": "codex", "model": "..."}}}
```

Then run `aem remote-connect HOME_FOLDER --launch`:

- Start it in an interactive tmux window. The assistants open as new windows of that tmux session.
- Start it in the project folder. The assistants work there.
- Keep your normal `HOME`. `HOME_FOLDER` is only the argument. The assistants use your own sign-in and settings.

It writes `members.json` itself, so use a folder without a hand-written one. A later `--launch` takes back the assistants that still run. It stops none. It types only in the tmux session that you call it from. If an ended assistant's window is in another session of that server, start from there or close the window. If a start was lost before its process was recorded and the window can't be found, `--launch` refuses to start that assistant again. Make sure that it does not run, then remove its entry from `launched.json`. Without `--launch` nothing is started.

### The adapter dashboard

The dashboard shows local members, connection status, the age of central contact, and pending or uncertain delivery. It uses the Members and Timers panes and the keys of `aem dash`. Timers here are only the deadlines that the connector's own members report. They appear only while there are any. AEM's central schedules, monitors and timed tasks are not in this view. Look for them in `aem dash` on the central team. `a`, `c` and Tab change the pane, arrows, Page Up and Down, Home and End move, and Space opens the details. Enter or `w` goes to the window when the local adapter can verify the target. Press `q` to end the adapter.

The dashboard follows session renames reported by Claude Code's session registration or a verified Codex status line snapshot. Press Space on a renamed member to see its permanent ID. Selection, window jumps, tasks and commands use that ID. Central AEM keeps its own roster names.

Names can contain up to 40 ASCII letters, digits, dots, underscores or hyphens and must start with a letter or digit. The dashboard falls back to the ID if it cannot verify the name, if two names match, or if a name matches another member's ID. These comparisons ignore case. If a single reading fails, the last verified name stays for that reading only.

`aem remote-dash HOME_FOLDER` is an optional read-only viewer of the same adapter, for another terminal on that host. There `q` closes only the viewer. With redirected output, it prints one plain snapshot.

| What happens | What the connector does |
| --- | --- |
| The connection is lost, or the central end fails | connects again after 1 second, then 2, 5, 10, 30 and at most 60 |
| No welcome within 30 seconds | counts as lost |
| Unknown or changed host key, or a refused key | stops, because a person must look |
| Another team or connector, a newer connector, other output than messages | stops and says why |
| The lead changes this connector’s binding | only this connection ends. It reconnects with the new binding or stops if its registration no longer matches |

- **Host checks can't be turned off.** AEM ignores the user's ssh settings and agent, and gives each option itself. A jump host or proxy is therefore not possible yet.
- The central end returns protocol refusals and records transport failures in the team's `loop.log`. It closes the connection after 60 seconds without a message.
- **Another transport:** `remote-serve` only uses stdin and stdout. It trusts whoever starts it, so the transport must check the other side.
- A member's session gets a new process ID when it restarts. Update `members.json` then, and start the connector again.

## Commands and access

The connector accepts only structured actions. It constructs the fixed line locally, checks the bound process and session again, and uses the member's built-in adapter to deliver it. For Claude Code, that adapter verifies the socket peer and transcript receipt. Each member must allow `next`. Allowing `inbox` also enables automatic inbox wakes. The connector never restarts, clears or stops assistants. It launches them only with `--launch`.

The member's fixed line supplies its local directory, such as `HOME_FOLDER/m2`. Use that directory as `--dir` with each command below. A private claim selects the member. An explicit `--from` must agree. Each member has one outstanding command at a time.

| Command | JSON result |
| --- | --- |
| `aem next [--task N]` | Tasks, acceptance checks, answers, timing and machine requirements. An empty tasks list means no assignment. Respect any stop or central file warning. |
| `aem report N DONE "summary" --file LOCAL_FILE` | Stored report and any follow-on tasks. Normal report states and flags apply. Only the UTF-8 report text crosses the pipes. |
| `aem inbox` | Conversations, unread counts and invites |
| `aem chat read REF [--after N]` | Messages visible to this member |
| `aem chat send REF "body"` | The conversation and message IDs |
| `aem chat ack REF --through N` | Read acknowledgement |

Central jobs, state files, handoffs and answer attachments stay on the central machine. Use self-contained tasks and plain answers. Assignment fields, chat and report content are shared as written. Keep sensitive paths and secrets out of that text. A message including its JSON encoding must fit in 256 KiB. A connector is trusted for all its bound members. Local claims prevent accidental impersonation, and the private test assumes a trusted operating system account. Separate directories under one account do not isolate hostile workers.

## Disconnects

Without a heartbeat for 15 seconds or on a closed connection, a member is offline. After 120 seconds without a heartbeat it is lost. A member that has never connected also appears lost. The lead gets one notice per loss. Check the named connector, registration and session. Its running work stays assigned.

Version 2 journals action numbers and outcomes before acknowledging them. The team queries unresolved actions on reconnect. It never resends an uncertain delivery. Inspect the bound session before acting manually. Keep the journal and its lock on local storage. Never copy, replace or remove them while a connector is running.

The team commits each operation and its saved reply together. The connector repeats an unanswered request with its original ID after restart. If the CLI reports an unknown result, check the task or chat before submitting again. A manual retry creates a fresh request. Returned replies may repeat, and restoring an old database can lose later results. An unresolved action blocks further actions for that member until its connector returns.
