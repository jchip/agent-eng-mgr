# Remote members (design for review)

A member's assistant can run on a second machine while the team stays central. A small process there, the **connector**, dials in to the central machine. The current prototype uses stand-in assistants and a private test transport. CLI integration is pending.

AEM ships the Claude Code, Codex, and agy adapters and runs them in-process by default. The optional connector will use the same built-in adapters. Local and remote members can share a team.

```
second machine                                      central machine
assistant  <- driver ->  connector  == stdin/stdout ==  serve  ->  eng.db  <-  AEM loop
(shell, tmux, hooks)     (journal)     of one ssh                      (state, send commands)
```

## Who owns what

| Central | Connector |
|---|---|
| tasks, reports, chat, notices, timers | assistant, shell, tmux or Zellij, hooks |
| the durable result of each action | a journal of the actions it received |
| which connector may act for which member | worktrees, credentials, panes and local paths |
| the name of the host in status | how an action is typed safely |

The connector never opens the database. It gets no command text, only the name of a fixed action. Its sessions run already and are named one by one in its own settings.

## How it fits the loop

The loop does not change. A member without `agent` can have a `state` and a `send` command today. For a remote member both only use the central database:

- `state` prints the last status that the connector sent.
- `send` turns the fixed line into an action, queues it, and waits up to 25 seconds for a result.
- `serve` runs once per connection. It passes queued actions on and answers requests.

## Messages

One JSON object per line, at most 256 KB. Every field and type is checked, and an unknown field is refused. `eng/domain/remote.py` has the full list.

| To central | To the connector |
|---|---|
| `hello`: version, journal, run, boot, dial, members with session, actions and last action number | `welcome` or `refuse` |
| `status`: state, session, tokens, quota, model | `action`: ID, number, member, session, name, arguments |
| `outcome`: action ID, result, reason | `query`: ID and number. What happened to this action? |
| `request`: ID, number, member, operation, arguments | `reply`: request ID, done or not or unknown, text |

- **Actions:** `next`, `save`, `clear`, `compact`, `stop`, `later`, `end-wait`, `inbox`. A member can take an action only if the owner allows it and the connector offers it.
- **Requests:** `next`, `report`, `chat-read`, `chat-send`, `chat-ack`. A report carries its text, because a remote path means nothing here.
- **Session:** a mark made by the connector. It says "same" or "another", nothing else. The connection ID is made centrally.

## One delivery at most

| Result | Meaning | `send` exits with |
|---|---|---|
| delivered | the assistant has it | 0 |
| refused | surely nothing was typed | 2 |
| uncertain | it may have been typed, so it is not sent again | 3 |

1. Central saves "sent" before it sends. The connector saves "uncertain" before it types, and the real result after that.
2. A member has one open action at a time. It is bound to the session that was there when it was queued.
3. The connector checks session and idle state again right before typing.
4. After a lost connection central asks what happened. It never sends the action again. The next section says what the answer proves.

## What a new connection can prove

"I don't know this action" is no proof by itself. The action may still sit in the old connection, or another process may be typing it. So the answer to a query depends on who gives it:

| The connector says | Central stores |
|---|---|
| a saved result | that result |
| unknown, and it is the same process that central sent the action to | refused |
| unknown, and it is another process, also one with the same journal | uncertain |
| too old for the journal, or another journal | uncertain |

- **Before it says unknown,** the connector saves the number of the action as used. If the action still arrives, it is not typed.
- **Numbers:** each member has a counter for actions and one for requests. Only a number above all earlier ones is new. Both sides keep the last 20 results, but the counters stay. So an old copy never runs again, however late it comes.
- **One live connector per journal:** the process holds a lock until it ends. Before each write it checks that lock and journal are still the files it opened. If not, it stops without typing.
- **Newer wins:** the journal counts its starts (`boot`), and each start has a random ID (`run`) and counts its connections (`dial`). Central refuses an older start, an older connection and a journal that was replaced.

## A request runs once

Its effect, its number and its answer are one database commit. The connector saves the request before it sends it, and repeats it with the same ID until it has an answer, also after a restart.

- Central died before the commit: nothing happened, and the repeat runs it.
- Central died after the commit: the repeat gets the saved answer.
- The answer is no longer saved: the reply says `unknown`. It doesn't run again, and it is not a failure.

An operation gets the open database and must not commit by itself. A file that it writes is outside this promise, so it is named after the request ID.

## What stays open

- **Uncertain stays uncertain.** Nobody can tell afterwards whether a crashed connector had pressed Enter. The lead must look.
- **A copied journal** on another machine can't be seen by a lock. Central accepts only the newest start, and never calls its missing entries refused. But the older process can still type the one action that it already got.
- **A deleted journal and lock** end the protection between two local processes for the short time between the last check and the key press.
- **The same request asked twice** by an assistant is two requests. Only repeats by the connector are recognised.
- **An answer can arrive twice** at the assistant if the connector dies right after it passed it on.
- **Central from an old backup** forgets answers and replaced journals. Its action numbers go on from the connector's, but a report from after the backup is gone or could be sent anew.
- Locks and `fsync` count on a local disk. Don't put the journal on a network folder.

## Away without a second assignment

- No status for 15 seconds, or a closed connection: **offline**. The loop sees `unreadable`.
- After 120 seconds: **lost**. The loop sees `gone`.
- Neither counts as free. A running task stays with its member until the lead moves it.
- A newer connection of the same connector replaces the older one.

## Trust

- **Connector:** its name comes from the login, never from a message. It can act only for the members bound to it in the central settings.
- **Worker:** each assistant gets its own token from the connector, valid only there and only for itself. It never sees the ssh key.
- A connector is trusted for its own members. A taken-over second machine can report and chat as them, and nothing more.
- Task text goes to the second machine. Don't bind a member there if its tasks must not leave.

## Proposed SSH deployment

The connector would initiate an outbound SSH connection to the central machine. The deployment would use a dedicated connector credential and a restricted command bound to one team and connector identity. The transport and its access controls need verification before deployment.

## Settings (proposal)

```json
"remotes": {"box-b": {"host": "second-machine", "members": {"m3": ["next", "inbox"]}}}
```

AEM would derive `state` and `send` from this. The connector has its own local file with the terminal target of each member.

## Next steps

1. Settings: `remotes` with its checks, one connector per member, and the derived commands.
2. Commands `remote-serve`, `remote-state` and `remote-send`, with the operations of the central store.
3. A real driver around the existing guarded senders and readers, first for one assistant in tmux.
4. A local `aem` for remote assistants that passes `next`, `report` and `chat` to the connector with the worker token.
5. Status and dashboard: host, presence, open or uncertain actions. One notice when a member is lost.
6. Structured answers for `next`. The prototype removes central paths from the text, which is fragile.
7. Files: handoffs and task attachments are central paths today.
8. Tables for the remote state in place of one JSON value, and fewer write locks while waiting.
9. A trial with ssh between two real machines, including sleep and a changed network.

Not planned here: starting or restarting assistants on the second machine, shared worktrees, remote leads.
