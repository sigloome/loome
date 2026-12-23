# TAPD intake channel

The TAPD channel for [`triaging-intake`](../../../core/skills/triaging-intake/SKILL.md). Intake rules are in [intake.md](../../../core/delivery-workflow/docs/intake.md); [channel.json](channel.json) declares this source to the intake tool.

| Field | Value |
| --- | --- |
| `source` | `tapd` |
| `ref` | `story:<ID>` or `bug:<ID>` |
| `received_at` | the item's created time (`created`) |
| `due` | its planned end (`due`) |
| `priority` | converted from the TAPD priority (below), passed as `--priority` |

## Collect

1. Read open stories and bugs whose owner is the intake owner with the TAPD tools, following [../requirements/provider.md](../requirements/provider.md) (defaults, workflow end states, paging, owner matching).
2. Add each with `delivery.py work-item add --source tapd --ref story:<ID>` (or `bug:<ID>`) plus `--received-at`, `--due` and `--priority`. The work-item tool dedupes by source and ref.

Collecting never writes to TAPD. Importing a story, bug, or task automatically attaches a `mode: "auto"` completion callback (`cb-tapd-completion`, configurable to `"draft"`) handled by [../callback/README.md](../callback/README.md); already-imported `source=tapd` items resolve the same default callback on completion.

## Priority

Default conversion. A project may override it in its intake guide (`paths.intake_guide`).

| TAPD | Priority |
| --- | --- |
| 紧急 / urgent | P0 |
| 高 / high | P1 |
| 中 / medium | P2 |
| 低 / low | P3 |
