# Model-based member roles

Set `members.<id>.model` to manage a member's display name and seniority by model. The member ID stays fixed and continues to identify its tasks, reports, waits, and leases. Existing teams can keep setting `name` and `seniority` by hand.

| Seniority | Claude family | Gemini family | GPT family |
| --- | --- | --- | --- |
| Principal | Fable | Carbon | Astra |
| Staff | Opus | Neon | Sol |
| Senior | Sonnet | Helium | Terra |
| Junior | Haiku | Hydrogen | Luna, Reserve |

Versions within a family share its seniority. For example, `claude-opus-5-6`, `gemini-neon`, and `gpt-6.1-sol` all have staff seniority. A model outside these families gets an unknown rank and a lead notice. Unknown rank cannot meet a task's minimum seniority. The checker model `codex-auto-review` is reserved for automatic reviews. It cannot be configured on the team or take new work if observed.

Managed names use the effective rank followed by a number, such as `staff-2`. Members staying at the same rank keep their valid numbered names. New names use the lowest free number at the new rank. Names belonging to other member IDs, legacy members, groups, or leads are reserved. A vacant number can be reused, so use member IDs in commands and scripts that need a permanent reference.

Set `seniority` explicitly to override a model's rank. When editing a saved team, remove the generated `model_seniority` field to make the current rank an explicit override. Remove both fields to return to automatic seniority. Use `eng team plan` and `eng team apply` for changes that rename members.

The loop uses a current model observation for rank and naming as soon as it can associate it with the configured member. It keeps the last confirmed reading through temporary gaps and records it in `model_observation`. Changing the configured model, agent, or pane invalidates that observation. The configured model still determines what the launcher requests. The existing guarded `/rename` path updates native sessions when they can receive it. Running tasks and task rules stay attached to their original member IDs.

`meta.lead_models` assigns launch models by lead ID. `meta.model_defaults` sets a fallback per assistant (`claude`, `codex`, or `agy`) when the lead or member has no explicit launch model. Without an agent field, a member uses Claude. A model default does not turn a legacy member into a model-managed member. `meta.loop_pane` records a tmux pane ID such as `%7`.
