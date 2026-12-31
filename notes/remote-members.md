# Opt-in remote members in a private test team

A lead can attach one connector to a mixed team. AEM ships its Claude Code, Codex, and agy adapters and runs them in-process for local members. This first connector uses the shipped Claude Code adapter for prestarted sessions. It runs on the same machine as the central team and communicates over two pipes, with a host label for display.

Use this integration in a private test team. Outbound SSH transport for a second machine is being developed separately.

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
