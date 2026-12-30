# Model-based member roles

Set `members.<id>.model` to manage a member's display name and seniority by model. The member ID stays fixed and continues to identify its tasks, reports, waits, and leases. Existing teams can keep setting `name` and `seniority` by hand.

| Seniority | Claude family | Gemini family | GPT family |
| --- | --- | --- | --- |
| Principal | Fable | Carbon | Astra |
| Staff | Opus | Neon | Sol |
| Senior | Sonnet | Helium | Terra |
| Junior | Haiku | Hydrogen | Luna, Reserve |

Versions within a family share its seniority. For example, `claude-opus-5-6`, `gemini-neon`, and `gpt-6.1-sol` all have staff seniority. An effort suffix (`low`, `medium`, `high` or `xhigh`) does not change the rank: `gemini-4-neon-high` and its label `Gemini Neon (High)` are staff too. A model outside these families gets an unknown rank and a lead notice. Unknown rank cannot meet a task's minimum seniority. The checker model `codex-auto-review` is reserved for automatic reviews. It cannot be configured on the team or take new work if observed.

The top-level `model_roles` setting can override ranks or declare new families under `claude`, `gemini`, and `gpt`. Each family name uses lowercase letters, and each rank is one of `junior`, `senior`, `staff`, `srstaff`, or `principal`. For example, this setting changes Sol to senior and keeps the other built-in family ranks.

```json
{
  "model_roles": {
    "gpt": {"sol": "senior"}
  }
}
```

The table applies to configured and observed models. A bare family such as `sol` resolves only when it identifies one vendor. Use a vendor-qualified ID such as `gpt-6.1-sol` when the same family word belongs to more than one vendor. Reserve uses a GPT-qualified ID.

Managed names use the effective rank followed by a number, such as `staff-2`. Members staying at the same rank keep their valid numbered names. New names use the lowest free number at the new rank. Names belonging to other member IDs, legacy members, groups, or leads are reserved. A vacant number can be reused, so use member IDs in commands and scripts that need a permanent reference.

Set `members.<id>.name_override` to choose a display name for a managed member. The name then stays the same when the configured or observed model changes. The model, the seniority, and the member ID work as before.

```json
{
  "members": {
    "m1": {"model": "claude-opus-5-6", "name_override": "reviewer", "group": "workers", "levels": ["high"]}
  }
}
```

A chosen name follows the rules for names: letters, digits, and `._-`, at most 40. It cannot be another member's ID or chosen name, the name of a member without a model, a group, or a lead. Chosen names are reserved before numbers are assigned. If a chosen name is the generated name of another member, that member gets another number, and the plan shows it. Remove the field to return to a generated name. Use `aem team plan` and `aem team apply` for both changes. An earlier name still leads to its member until another member takes it. If several members of today had it and nobody has it now, AEM asks for the ID.

Set `seniority` explicitly to override a model's rank. When editing a saved team, remove the generated `model_seniority` field to make the current rank an explicit override. Remove both fields to return to automatic seniority. Use `aem team plan` and `aem team apply` for changes that rename members.

The loop uses a current model observation for rank and naming as soon as it can associate it with the configured member. It keeps the last confirmed reading through temporary gaps and records it in `model_observation`. Changing the configured model, agent, or pane invalidates that observation. The configured model still determines what the launcher requests. The existing guarded `/rename` path updates native sessions when they can receive it. Running tasks and task rules stay attached to their original member IDs.

`meta.lead_models` assigns launch models by lead ID. `meta.model_defaults` sets a fallback per assistant (`claude`, `codex`, or `agy`) when the lead or member has no explicit launch model. Without an agent field, a member uses Claude. A model default does not turn a legacy member into a model-managed member. `meta.loop_pane` records a tmux pane ID such as `%7`.
