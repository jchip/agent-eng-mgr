# Notes

- Manual setup, commands, and dashboard controls are in the [AEM reference](reference.md).
- The [threaded workflow proposal](workflow.md) covers event processing, task assignment, verification, retries and restart recovery.
- `design.md`: what AEM does and how it talks to the lead and the members.
- `team-json.md`: every field of the settings.
- `reshuffle.md`: the order of the team's tmux windows.
- `resize.md`: another size or model for a team that `aem start` made, and the way back.
- [Local adapters and lifecycle migration](embedded-adapter.md)
- [Remote members in a private test team](remote-members.md)
- [Remote adapter discovery, registration and gRPC over TLS](remote-gateway.md)
- `architecture.md`: the new structure in classes, the decisions behind it, and the steps to get there.

The rewrite is in progress. See the [implementation review](rewrite-review.md) for working features, compatibility decisions and outstanding risks.

See [assistant adapters](assistants.md) for the extension points, [Claude socket delivery](claude-socket.md) and [Codex delivery](codex-context.md) for transport checks, and [idle context rotation](idle-rotation.md) for how the engine uses session evidence.

The [team chat guide](chat-plan.md) covers direct messages, private groups, rooms, CLI discovery, fixed `inbox` wakes, and dashboard controls.
