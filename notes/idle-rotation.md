# Idle context rotation

Set `"manage_context": true` on a member to enable automatic rotation. An
external member, including Codex or Agy, needs both `send` and `answer_send`.
Choose an `answer_send` adapter that guards the empty input line, supports
the fixed `aem save`, `/clear`, and `aem next` lines, and reports success for
`/clear` only after verifying the reset. Managed members receive ordinary
`aem next` through that adapter to continue or pick up returned work in a
warm session. A custom `state` command can report `?` for an unavailable
token count.

Automatic saves, clears and restarts skip a fresh session, even if its
initial context is large. This applies to managed rotation, ordinary idle
cleanup, members marked out and the handoff before unrelated work.
Starting or continuing a task, answering, reporting, waiting for a log or
receiving a human prompt counts as work even at zero reported usage.
An empty `aem next`, a save, a resume line alone and other fixed housekeeping
do not count. A verified new session starts with its own work history.
Neither a lower token count nor time spent idle erases that history.

Observers can supply `user_prompt` as true for a non-housekeeping prompt,
false for a positively empty or fixed-only history, or omit it when unknown.
They can also provide `session_started_at` to separate older events.
The loop stores no prompt text. Managed rotation requires evidence of work
before starting or retrying a reset. Ordinary handoffs, idle cleanup and
out cleanup keep their cost thresholds. A small task can therefore leave
its session available for the next assignment.

The checkpoint starts after five idle minutes or halfway to the cache
deadline, whichever comes first. A free member with a known deadline
waits until the final ten minutes if that comes later. Set `limits.cache_minutes` for the member's
group when its cache lifetime is known. Routine reminders are suppressed while
context qualifies for a checkpoint. When usage and expiry are both unavailable,
the loop uses a five-minute deadline and starts the checkpoint halfway
through. An observed return from busy to idle starts that idle clock. With
only an estimated idle start, recorded work anchors the clock across restarts.

A completed task can use its validated report as the handoff. For unfinished
work or a missing fresh report, the loop sends the fixed `aem save` line once
and validates the file before clearing. The original deadline still applies
while a save is pending. When a measured session has no known deadline, the
loop gives the member five minutes to provide a handoff.

The loop records the reset attempt before Enter or external delivery.
A managed local clear requires a different session ID in the same pane
with the same agent process when process identity is available. The new
session must be idle with a verified empty or fixed-only history. A drop in
usage cannot confirm a reset. An external adapter confirms the clear
through its exit status after verifying the replacement. The loop
then uses the existing clear handoff message, which `aem next` displays.
Running main and side assignments, machine leases, and log waits keep their
existing state. A pending log wait stays quiet until it matches or times out.
A warm member can still receive a separate timed result. During a checkpoint
the result stays queued. An active timer postpones the clear.

If the cache expires without a usable handoff, or the reset fails or cannot
be verified, the loop alerts the lead once and pauses ordinary prompts and
follow-on work from reports. Explicit holds and current timed reservations can
still request a safe stop once the input is idle and the reset attempt has
finished. An uncertain reset stays pending for up to one minute while the
loop looks for confirmation. A later identifiable session change allows
normal decisions to resume. A member can also register a newly written handoff
with `aem save --file` after the pause. This allows a new verified clear
attempt with the fresh file, including on a transport with no session ID.

The loop retains the save request, reset attempt, and prompt pause across
engine restarts. A send prepared before a reset is rechecked against that
state before delivery. The native line guard and external adapter keep
prompts behind an idle, empty input line.
