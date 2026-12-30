# Agent Engineering Manager (AEM)

AEM runs a team of AI coding assistants. Your AI lead plans the work, reviews results, and reports back to you. AEM assigns tasks and tracks progress.

[![AEM dashboard showing five tasks running at once across two Codex members, two Claude Code members and one agy member](notes/images/aem-dashboard.png)](notes/images/aem-dashboard.png)

## Quick start

Start your lead assistant in the project, using a high-end model if available. Adjust the team in this prompt and paste it into the conversation.

```text
Be my lead and set up AEM for this project. Clone https://github.com/jchip/agent-eng-mgr.git
alongside the project or reuse an existing checkout. Follow notes/assistant-setup.md there.

Add five members to work with you.
- 2 on Claude Code with Opus
- 1 on Codex with Astra
- 1 on Codex with Sol
- 1 on agy with Gemini Neon

Make all five members eligible for low, medium and high tasks.

Handle the setup, start the team and verify that each member can receive work.
Tell me when the team is ready or if you need my help.
```

Once the team is ready, tell your lead what to work on. Ask the lead to update AEM, change the team, or report on progress.
