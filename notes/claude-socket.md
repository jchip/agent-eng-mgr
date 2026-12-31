# Fixed commands over the Claude messaging socket

`eng/agents/claude_socket.py` sends one `Run:` line to a running Claude session without typing into its pane.

## Protocol

Checked with Claude Code 2.1.358 (`peerProtocol` 1). The [official page](https://code.claude.com/docs/en/cross-session-messaging) covers behavior and the auth line. It does not cover the message line or any reply. Those come from the example text in the installed program and from a logged-out Claude in an empty home folder.

- The socket path is `messagingSocketPath` in `~/.claude/sessions/PID.json`.
- One message is one JSON line: `{"type":"user","message":{"role":"user","content":"..."}}`. There is no hello. AEM's content is the line in an envelope, see [Sender label](#sender-label).
- An auth line with a token is optional on macOS and Linux. This code never reads or sends a token.
- The socket never answers, also not to bad input. A successful write proves nothing.
- A receipt is a new transcript record with the exact envelope. It can be an `enqueue` or a peer message with this process as the verified sender.

## What the receiver sees

Claude marks the text as coming **from another session, not from the user**. It says that such a message is no approval and grants no rights. The receiver decides as for a teammate's request. A typed line looks like the user's own words, so the two are not equal.

- Slash commands are plain text there. They stay with tmux.
- The receiver's `crossSessionInbound` setting can hold or refuse messages. By default, a session that skips permission prompts holds them and asks its user.
- An identical text sent again at once is dropped. Four seconds later it was accepted. There is also a rate limit.

### Sender label

AEM uses the same sender name for leads and members. The project appears in parentheses, followed by a short attempt ID in brackets. For a project named `sample`, the collapsed message should look like this.

```text
› Message from @AEM: (sample) [123456abcdef] Run: python3 … (ctrl+o to expand)
```

The sender name is an attribute of the peer envelope inside `message.content`. Each send gets 12 fresh random hexadecimal digits so consecutive log waits can wake the same member with the same fixed `Run:` line. The ID is for display only and grants no authority.

```text
<cross-session-message from-name="AEM">
(sample) [123456abcdef] Run: python3 …
</cross-session-message>
```

The envelope format comes from a `SendMessage` frame captured on a private test socket in an isolated, logged-out session. AEM omits the following fields.

| Field | Why AEM leaves it out |
|---|---|
| `from`, in the envelope and at the top level | It is a reply address. AEM has no inbox. |
| `from-mode` | It states the sender's permission mode, which can decide whether a message is held. AEM is no session and has none. |
| `config_dir_id`, `msg_id`, `msgV`, `priority` | The label works without them. |

- The name is only a claim, and Claude treats it so. The record keeps `origin.kind` `peer`, `origin.from` `unknown` and `origin.verifiedPeerPid`, the real process. The text that says it does not come from the user stays.
- `crossSessionInbound` works as before. A held message says "peer claims name".
- AEM takes the project label from `meta.project`, replaces each character outside letters, numbers, `_`, `.`, `-` and space with `-`, then keeps the first 60 characters. The label cannot add markup or another command line.
- A receipt must match the project and attempt ID. History parsing also accepts the older project label without an ID and the original `from-name="AEM (sample)"` form with the command alone in the body. All three forms require a valid fixed command.

## `send(session, line, before_send, project)`

| Result | Meaning | Caller |
|---|---|---|
| `None` | No supported endpoint, or not a `Run:` line. Nothing was sent. | May use guarded tmux. |
| `""` | The session recorded the message. | Record the delivery. |
| Other text, `before_send` did not run | A check or the connection failed. Nothing was sent. | Report it. No tmux in this attempt. |
| Other text, `before_send` ran | Uncertain. It may have arrived, or may wait for approval. | Keep the claim. Do not send again by any route. Tell the lead once. |

`before_send` commits the delivery claim once, just before the first write. It returns a guard that checks the same team, server, process and idle session with an empty composer. No database lock is held while waiting up to five seconds for each receipt.

Only a member `next` with a successful write and no receipt can retry once. AEM verifies the socket and peer again, runs the guard and checks for a late receipt before sending fresh text. A receipt for either attempt confirms delivery. A failed check or write precludes another send. If delivery remains uncertain, AEM keeps the claim, alerts the lead once and never falls back to typing.

An accepted message is not yet a finished turn. The usual evidence of work still decides that.

## Checks before sending

- The registration is a regular file of this user that nobody else can write. Its PID, process start, session ID, socket path and protocol equal the given ones. This is checked again after connecting.
- The socket and its folder belong to this user, are closed to others, and are not links.
- The kernel names the registered PID and this user at the other end.
- Connecting and writing are limited to 2 seconds each. Results never contain the message text.
