# Codex context delivery

Use this command as `send` and `answer_send` for a member, with flags and values as separate arguments in the configured list.

```text
python3 eng/agents/codex_input.py --dir TEAM_DIR --from MEMBER [--pid PID]
```

The adapter reads one exact fixed line from stdin. Members can receive the existing `eng next`, `eng save`, and `eng stop` lines, plus `/clear`. For a lead, pass `--lead` and use the configured lead ID in `--from`. Lead mode accepts the fixed `eng notices` line and `/compact`. The optional `--pid` pins the foreground Codex process.

Delivery requires the pinned tmux server, a verified foreground Codex process, and an empty supported composer. Wrapped drafts, dialogs, active terminal work, and unreadable screens cause refusal. A clear succeeds when the adapter sees a new blank chat at 100% context. It refuses a clear on an already blank chat because there is no visible change to verify.

To use native delivery, start a local Codex pane with the built-in thread ID footer declared for that process. Keep this layout in the pane while using native delivery. The declaration lets the adapter distinguish the unlabeled UUID from a title or branch.

```sh
codex -c 'tui.status_line=["model-with-reasoning","context-remaining","thread-id","status"]'
```

For an eligible fixed message, the adapter checks that the foreground executable supports `queue --thread … --message …` and rechecks the placement, empty composer, and UUID before submission. A missing thread ID or unavailable queue support uses guarded tmux delivery. `/clear` and `/compact` use the guarded composer route. A successful native response confirms enqueueing. [Codex CLI queue reference](https://learn.chatgpt.com/docs/cli/reference#codex-queue)

Different panes can receive commands concurrently. A second delivery to the same pane returns busy (exit 2) before sending. An enqueue attempt ends the delivery, including on error or timeout. If delivery becomes uncertain (exit 5), inspect the pane before taking further action.

In a fresh member chat, run the fixed `eng next` line for the member ID and read the handoff named in its output when present. In a fresh lead chat, run the fixed `eng notices` line for the lead ID to read the team inbox.
