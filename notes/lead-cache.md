# Lead cache notices

Set `meta.lead_panes` to pin each lead and, for non-Claude leads, set
`meta.lead_agents` to a map from lead ID to `codex`, `claude`, or `agy`.
Leads without an agent entry use Claude Code. Configure the team's tmux server
as usual and confirm its pin. `limits.cache_minutes` may give a lead ID its
estimated cache lifetime; the default is 30 minutes. The alert window starts
10 minutes before the default expiry. For shorter lifetimes the margin is at
most one third of the lifetime.

The loop tracks an observed idle episode in the team database. A verified,
nonempty idle lead can receive one fixed `eng notices` command in its alert
window. Empty, busy, waiting, unverified and expired episodes do not receive
this alert. A new observed turn rearms it; restarting the loop does not.
The estimate starts with the first observation when earlier activity is not
available. Cache-only notices do not trigger regular notice retries. The
immediate response to an eng-issued ping is treated as part of that ping, so
it does not create an alert loop. Activity observed shortly afterward may be
indistinguishable from that response.

If the Codex adapter cannot verify an idle composer without a usage field, the
alert is reported as unavailable in status and the dashboard. The loop does not
weaken the input guard or repeatedly try that episode.

A lead can run `eng compact --from LEAD` to request one `/compact`. The loop
waits until the same pinned lead is idle, checks the current server and pane,
and uses the appropriate guarded input path. Requests expire with the lead's
configured cache lifetime and are not transferred to another pane or session.
No compaction is automatic. If a delivery may have happened but cannot be
verified, it is not automatically retried. A new request can be made after
checking the lead pane. An uncertain regular notice delivery is held until the
lead reads its notices.
