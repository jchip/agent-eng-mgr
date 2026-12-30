# Fixed commands over the Claude messaging socket

`eng/agents/claude_socket.py` sends one `Run:` line to a running Claude session without typing into its pane.

## Protocol

Checked with Claude Code 2.1.358 (`peerProtocol` 1). The [official page](https://code.claude.com/docs/en/cross-session-messaging) covers behavior and the auth line. It does not cover the message line or any reply. Those come from the example text in the installed program and from a logged-out Claude in an empty home folder.

- The socket path is `messagingSocketPath` in `~/.claude/sessions/PID.json`.
- One message is one JSON line: `{"type":"user","message":{"role":"user","content":"..."}}`. There is no hello.
- An auth line with a token is optional on macOS and Linux. This code never reads or sends a token.
- The socket never answers, also not to bad input. A successful write proves nothing.
- A session that accepts a message records it in its transcript at once: an `enqueue` record with the exact text. That record is the receipt.

## What the receiver sees

Claude marks the text as coming **from another session, not from the user**. It says that such a message is no approval and grants no rights. The receiver decides as for a teammate's request. A typed line looks like the user's own words, so the two are not equal.

- Slash commands are plain text there. They stay with tmux.
- The receiver's `crossSessionInbound` setting can hold or refuse messages. By default, a session that skips permission prompts holds them and asks its user.
- An identical text sent again at once is dropped. Four seconds later it was accepted. There is also a rate limit.

### Sender label

Claude Code 2.1.358 on macOS kept the generic sender heading for AEM's fixed `next` and `notices` lines. In isolated, logged-out `-p` sessions, adding `senderName` at the top level, under `message` or under `origin` had no visible effect. The same held for top-level `name`, `displayName`, `fromName`, `from_name` and `sender_name`.

The receiver recorded the exact line in the queue. Its transcript kept `origin.kind` as `peer`, `origin.from` as `unknown`, and `origin.verifiedPeerPid` equal to the sending process. Neither record contained the label. These checks cover protocol 1 with an independent sender and the headless transcript. They do not establish what an interactive client or another version might display. AEM leaves the frame unchanged.

## `send(session, line, before_send)`

| Result | Meaning | Caller |
|---|---|---|
| `None` | No supported endpoint, or not a `Run:` line. Nothing was sent. | May use guarded tmux. |
| `""` | The session recorded the message. | Record the delivery. |
| Other text, `before_send` did not run | A check or the connection failed. Nothing was sent. | Report it. No tmux in this attempt. |
| Other text, `before_send` ran | Uncertain. It may have arrived, or may wait for approval. | Keep the claim. Do not send again by any route. Tell the lead once. |

`before_send` runs after all checks, just before the first byte. Its exceptions pass through, and nothing is sent. It should commit the claim and must not hold a database lock afterwards: waiting for the receipt can take 5 seconds.

An accepted message is not yet a finished turn. The usual evidence of work still decides that.

## Checks before sending

- The registration is a regular file of this user that nobody else can write. Its PID, process start, session ID, socket path and protocol equal the given ones. This is checked again after connecting.
- The socket and its folder belong to this user, are closed to others, and are not links.
- The kernel names the registered PID and this user at the other end.
- Connecting and writing are limited to 2 seconds each. Results never contain the message text.
