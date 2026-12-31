# Lead cache notices

Set `meta.lead_panes` to pin each lead and, for non-Claude leads, set
`meta.lead_agents` to a map from lead ID to `codex`, `claude`, or `agy`.
Leads without an agent entry use Claude Code. Configure the team's tmux server
as usual and confirm its pin. `limits.cache_minutes` may give a lead ID its
estimated cache lifetime; the default is 30 minutes. The alert window starts
10 minutes before the default expiry. For shorter lifetimes the margin is at
most one third of the lifetime.

The loop tracks an observed idle episode in the team database. A verified,
nonempty idle lead can receive one fixed `aem notices` command in its alert
window. Empty, busy, waiting, unverified and expired episodes do not receive
this alert. Restarting the loop does not repeat it.

The estimate starts when the latest observed turn ended, whoever started it: the
person, a regular `aem notices` wake, the alert itself or a compaction. A line
that AEM sent also counts, so a turn too short to be seen is not missed. Without
an earlier turn the estimate starts with the first observation. A finished turn
or a new session retracts an alert that was not read.

A turn allows another alert, unless it only answers a cache alert or compacts.
Otherwise alerts would cause each other. If the lead reads new events in the
answer to an alert, that turn counts as work and allows another one. An item
that is only still open does not. Cache-only notices do not trigger regular
notice retries. Other activity right after an alert may be indistinguishable
from the answer to it.

The Codex adapter accepts a missing usage field only for a lead whose idle
composer has a recognized named model and shortcut footer. If it cannot verify
that composer, the alert is reported as unavailable in status and the dashboard. The loop does not
weaken the input guard or repeatedly try that episode.

A lead can run `aem compact --from LEAD` to request one `/compact` for its own
session. For a member, use [`aem checkpoint`](idle-rotation.md#a-checkpoint-on-request). The loop
waits until the same pinned lead is idle, checks the current server and pane,
and uses the appropriate guarded input path. Requests expire with the lead's
configured cache lifetime and are not transferred to another pane or session.
By default, only an explicit request starts compaction. If delivery is
uncertain, AEM waits for a new request after the lead checks the pane.
An uncertain regular notice delivery is held until the lead reads its notices.

Notice reads and sends use the same durable fence. The `aem notices` command
waits briefly for an active send before reading; mode and team configuration
changes report that a delivery is in progress until the send finishes. If a
sender exits unexpectedly, the next operation recovers its claim without
repeating a possibly delivered command.

## Low context

When a verified lead has 20% of its context left or less, AEM writes one notice
for the lead inbox in the same round, also while the lead is busy. The first
observation counts too. The dashboard shows the lead and its current percentage
under Needs the Lead until it recovers, even after the notice was read. The
usual fixed `aem notices` command goes to the lead at the next safe idle moment.
Nothing is typed into a busy or unverified pane.

The warning is stored in the team database. It is not repeated while the
context stays low, through new turns, missing readings or a restart of AEM. A
reading of 25% or more ends it and retracts an unread notice. After that, a new
fall to 20% warns again. Another session or pane also ends it.

Only a remaining percentage that the assistant shows is used. Codex shows one.
AEM reads none from Claude Code or agy, so those leads get no such warning. An
adapter that supplies `context_left` gets it without other changes.

The inbox is shared. With several leads, an idle lead may receive the notice
about another one. The notice names the lead with little context. This warning
and the idle cache notice above are independent.

## Optional automatic compaction

Set `limits.lead_compact_percent` to a map of lead IDs to whole percentages
from 1 to 20. For example, `{"lead": 10}` enables automatic compaction for
`lead` at 10% remaining or less. Other leads still receive just the 20% warning.

When an opted-in lead crosses the limit, also while it is busy, AEM queues an
automatic compaction in the database. At the first verified idle moment, the
loop checks the percentage again and uses the guarded `/compact` path before the
usual notice wake. It never interrupts work or sends `/clear`.

A missing reading, a percentage above the limit, a changed pane or session, or a
live waiter prevents delivery. The queued compaction has no lifetime of its own,
so a long busy period does not end it. It waits while the prompt cache is at its
end. A blocked attempt stays queued and needs a new check. The low-context
warning says that a compaction is queued only if one is.

A recovery to 25% or more, or another process or session, ends each request that
belongs to the low context, also between the check and the send. A manual
request at a healthy level stays. A manual request keeps its own time limit,
which is the `cache_minutes` of that lead.

A pending manual request takes priority. Either kind of compaction counts
for the current warning episode, even after a loop restart. Recovery to 25%
allows another episode. If compaction might have been delivered, check the
pane and make an explicit request to resume compaction on that pin. Read
the inbox to resolve an uncertain notice delivery.
