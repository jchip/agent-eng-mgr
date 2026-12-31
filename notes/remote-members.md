# Opt-in remote members in a private test team

A lead can attach one connector to a mixed team. AEM ships its Claude Code, Codex, and agy adapters and runs them in-process for local members. The connector uses the shipped Claude Code adapter for prestarted sessions. It can connect locally over pipes or from another machine over SSH.

Use this integration in a private test team. To use two machines, see [Connect another machine over ssh](#connect-another-machine-over-ssh).

## Set up a private test

1. Use a temporary team, a private terminal server and a separate, owner-only connector home on a local disk. Give the connector home mode `0700`. Use absolute paths composed of letters, digits, underscores, dots, hyphens and slashes.
2. In a copy of the team's settings, leave local members unchanged. For each remote member, keep the usual name, group and levels. Choose `"agent": "claude"` or omit it. Remove local pane, window, state, send, answer_send, restart and manage_context settings. Add this top-level field and install the complete settings with `aem config FILE --from LEAD --dir TEAM`.

```json
"remotes": {
  "box": {
    "host": "second",
    "members": {"m2": ["next", "inbox"]}
  }
}
```

3. Use a prestarted stand-in with its own private Claude messaging socket, session registration and transcript under the connector home. In `members.json` there, bind exactly the configured member IDs to their actual process IDs and session IDs. Each process may appear once. The example values are illustrative.

```json
{"m2": {"pid": 1234, "session": "sample"}}
```

4. Run `aem remote box HOME_FOLDER --from LEAD --dir TEAM` in the foreground. It starts just the connector. Use `aem status --json --dir TEAM` to check the member's host, presence, session mark, state and pending actions under `remote`. Start the loop with `aem run --dir TEAM` and choose live mode only for the disposable test team when ready to exercise delivery. Use Ctrl-C to stop the connector. Restart with the same directory after a disconnect.
5. For a self-contained exercise with a simulated session, run `cd tests` and `python3 -m unittest test_remote_members test_remote test_remote_fencing`. The tests create the private team, registration, socket and transcript. They require no assistant account.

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
6. Add a restricted key with the fixed command below to `authorized_keys` for the account that owns the team folder. Removing the key blocks future logins. Remove the connector binding to end access through an active connection as well.

```
restrict,command="python3 /path/to/eng/eng.py remote-serve box --dir /path/to/team" ssh-ed25519 AAAA... box
```

**Start:** run `aem remote-connect HOME_FOLDER` on the second machine. It stays in the foreground. Ctrl-C ends it.

Open `aem remote-dash HOME_FOLDER` in another terminal on the connector host. The dashboard shows local members, connection status, the age of central contact, and pending or uncertain delivery. Use the arrow keys to select a member and Enter to jump when the local adapter can verify the target. Press `q` to close the dashboard. With redirected output, the command prints one plain snapshot.

| What happens | What the connector does |
| --- | --- |
| The connection is lost, or the central end fails | connects again after 1 second, then 2, 5, 10, 30 and at most 60 |
| No welcome within 30 seconds | counts as lost |
| Unknown or changed host key, or a refused key | stops, because a person must look |
| Another team or connector, a newer connector, other output than messages | stops and says why |
| The owner changes `remotes` | connects again with the new settings. It stops if the member list no longer fits |

- **Host checks can't be turned off.** AEM ignores the user's ssh settings and agent, and gives each option itself. A jump host or proxy is therefore not possible yet.
- The central end returns protocol refusals and records transport failures in the team's `loop.log`. It closes the connection after 60 seconds without a message.
- **Another transport:** `remote-serve` only uses stdin and stdout. It trusts whoever starts it, so the transport must check the other side.
- A member's session gets a new process ID when it restarts. Update `members.json` then, and start the connector again.

## Commands and access

The connector accepts only structured actions. It constructs the fixed line locally, checks the bound process and session again, and uses the built-in Claude adapter to verify the socket peer and transcript receipt. Each member must allow `next`. Allowing `inbox` also enables automatic inbox wakes. The connector never launches, restarts, clears or stops assistants.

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
