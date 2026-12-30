# Idle context rotation

Set `"manage_context": true` on a member to enable automatic rotation. An
external member needs both `send` and `answer_send`. Its `answer_send` adapter
must guard the idle input line, accept the fixed `eng save`, `/clear`, and
`eng next` lines, and report success for `/clear` only after verifying the
reset. Managed members receive ordinary `eng next` prompts through the
non-clearing adapter so they can continue or pick up returned work in a warm
session.

The checkpoint starts after five idle minutes or halfway to the cache
deadline, whichever comes first. Rotation requires evidence of used context,
even a small amount. A completed task can use its validated report as
the handoff. With unfinished work or no fresh report, the loop sends the
fixed `eng save` line once and validates the submitted handoff before
clearing. The original deadline still applies while a save is pending. With
no known deadline, the loop gives the member five minutes to provide a handoff.

The loop records the reset attempt before Enter or external delivery.
A locally typed clear is confirmed by an empty, new session in the same
pane with the same agent process when process identity is available.
An external adapter confirms the clear through its exit status. The loop
then uses the existing clear handoff message, which `eng next` displays.
Running main and side assignments, machine leases, and log waits keep their
existing state. A pending log wait stays quiet until it matches or times
out. An active timer postpones the clear.

If the cache expires without a usable handoff, or the reset fails or cannot
be verified, the loop alerts the lead once and pauses automatic prompts for
that member. An uncertain reset stays pending for up to one minute while
the loop looks for confirmation. The saved handoff remains available. A
later identifiable session change allows normal decisions to resume. For a
transport that cannot identify its session, the lead can inspect the pane
and use a manual `eng next` after resolving the reset.

The loop retains the save request, reset attempt, and prompt pause across
engine restarts. A send prepared before a reset is rechecked against that
state before delivery. The native line guard and external adapter keep
prompts behind an idle, empty input line.
