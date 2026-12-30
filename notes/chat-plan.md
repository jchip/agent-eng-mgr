# Team chat proposal

**Planning only.** Nothing here is enabled. The commands, storage and defaults below are proposals for review.

## What a member sees

Use the existing team IDs and the team database. Everyone, including the lead, gets an inbox. The inbox follows the ID across assistant restarts, compaction, context resets and pane moves. Reusing a team ID keeps its history.

| Conversation | Who can participate | Who can read history |
| --- | --- | --- |
| Direct message | Exactly two participants. Opening the pair again finds the same conversation. | Only the pair. Either can mute it. |
| Private group | A creator invites members. Each can accept, decline or leave. An active member can invite another participant. | Active participants, from their most recent join. Invitations reveal the group and inviter only. |
| Room | Discoverable in the team directory. Anyone on the team can join or leave. | Active participants, from their most recent join. The directory shows the topic and member count. |

The lead participates under the same rules. Leaving ends delivery and pending notifications. Rejoining starts a new membership interval. Removing a team member ends all memberships. Taking someone temporarily out of rotation only pauses wakes. Empty groups become inactive. Rooms remain discoverable until archived.

For example, a member can ask a second member for help in a DM, invite the lead and reviewer into a private group for a decision, then post the agreed outcome to a room. Each step requires an explicit send. A task reference links to the task without copying its contents or changing its state. An answer that should unblock work still goes through the existing task answer command.

## Proposed interaction

The CLI comes first. The dashboard uses the same operations. These examples illustrate the flow with generic identities.

```text
eng chat dm m2 --from m1 --stdin
eng chat group create review --invite m2 --invite lead --from m1
eng chat accept g1 --from lead
eng chat rooms --from m2
eng chat join build --from m2
eng chat send build --from m2 --stdin
eng chat inbox --from lead
eng chat read g1 --after 40 --limit 20 --from lead
eng chat ack g1 --through 46 --from lead
eng chat leave build --from m2
```

Use stable conversation IDs in scripts. Reject ambiguous names. Provide room creation, invitation, decline, membership listing and per-conversation mute controls. Return a message ID on send. Reading a page never advances the cursor past it. Acknowledging a specific page advances a participant's cursor monotonically. New arrivals during a read stay unread. Never mark a message read merely because a notification reached a pane.

Add a Chat view with unread counts, a conversation list, a paged thread and a room directory. Select a team ID to view its inbox or reply. Render sender, conversation, time and optional task reference separately from the body. Escape terminal controls. Start with bounded plain text and no executable markup, file attachments or automatic forwarding.

## Boundaries and storage

| Owner | Responsibility |
| --- | --- |
| Domain | A conversation owns membership, visibility and posting rules. A membership records join, leave, mute and read position. A message is immutable. |
| Application service | Resolve team IDs, apply membership rules and commit once. CLI and dashboard call this service. |
| Store | Team SQLite tables for conversations, membership intervals, invitations, messages and pending wakes. Use a numbered migration. Keep existing task handoffs and lead notices separate. |
| Engine | Coalesce eligible unread events into a wake for a recipient. Check current membership, mode, availability and delivery claims at dispatch. |
| Assistant adapter | Deliver the same approved fixed inbox command through the assistant's available transport. It never sees a chat body, room name or sender-supplied command. |

Use a unique canonical participant pair for DMs. Order messages by a database sequence, including when timestamps tie. Index active memberships by participant and messages by conversation and sequence. A client request ID scoped to the sender makes retried sends idempotent. Store the message and notification eligibility in one transaction. A leave racing a send must give the same result as one complete operation followed by the other.

Assume one trusted team. Use `--from` as AEM does today. Membership determines routing and what the app displays. Anyone with database access can read stored messages.

## Wakes, cost and failure handling

1. Keep inboxes durable even with no running assistant. Default to one wake for unread DMs, private group invitations and explicit mentions. Other group and room traffic stays in the inbox. Mutes suppress wakes. No automatic replies or broadcast mentions.
2. Batch pending conversations per recipient. Avoid waking someone who is busy, waiting for approval, offline or out. Defer when the session needs a handoff or reset. Chat traffic must never keep a cache warm by itself. A fixed inbox check with no messages contributes no work. Reading or responding to a real message counts as session activity.
3. Deliver only a new, reviewed fixed inbox action. Use the same identity, idle and input guards as other AEM commands. Treat retrieved text as attributed peer content with no approval or task authority. Notification delivery does not claim a task or consume a lead notice.
4. Restore pending notifications on restart. Retry known pre-send failures with backoff. Record uncertain outcomes for inspection and keep the unread items available. A second transport must never resend a possibly accepted request. Acknowledgment clears only notifications covered by the cursor.

## Proposed rollout and acceptance checks

1. **History.** Test migration, pair uniqueness, tied timestamps, duplicate posts, simultaneous sends, unread recovery and switching assistants under the same member ID.
2. **CLI and membership.** Deliver DMs, invitations, groups and room discovery. Test lead parity, identifier reuse, leave during send, rejoin, membership revocation and a message arriving during acknowledgment.
3. **Notifications.** Exercise each adapter with private fixtures. Test a busy participant, paused engine, delivery uncertainty, restart, a burst of mentions, muted rooms and attempts to inject commands. Assert that no body reaches an assistant's input or a log.
4. **Dashboard.** Add navigation, pagination and composing. Check narrow terminals, control characters, membership changes while viewing and consistency with the CLI.

These are design milestones. No implementation tasks are scheduled by this proposal.
