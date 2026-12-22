# GitLab intake channel

The GitLab channel for [`triaging-intake`](../../../core/skills/triaging-intake/SKILL.md). Intake rules are in [intake.md](../../../core/delivery-workflow/docs/intake.md); [channel.json](channel.json) declares this source to the intake tool.

| Field | Value |
| --- | --- |
| `source` | `gitlab` |
| `ref` | `<project_path>#<iid>` (for example, `group/project#42`) |
| `received_at` | `created_at` |
| `due` | `due_date` (only when present) |
| `requester` | `author.username` |
| `assignee` | `assignees[].username` |
| `kind` | `bug` when the `bug` label is present; otherwise `feature` or `improvement` per project labels |
| `priority` | converted from GitLab priority labels (below), passed as `--priority` |

## Collect

1. Read open issues assigned to the intake owner via GitLab MCP `list_issues(assignee_username=[owner], scope="all", state="opened")`. Prefer `list_issues` with `assignee_username` and `scope="all"` over `my_issues`, because `my_issues` can miss cross-project or group issues depending on token and scope.
2. Fetch full issue details with `get_issue` when needed (for example, description, labels, or `due_date`).
3. Add each issue with `delivery.py intake add --source gitlab --ref <project_path>#<iid>` plus `--title`, `--summary`, `--requester`, `--assignee`, `--kind`, `--received-at`, `--due` (when present), `--priority`, and `--link`. The intake tool dedupes by `(source, ref)`.

Collecting is strictly read-only: never write back to GitLab during collection. Importing an issue automatically attaches a `mode: "auto"` completion callback (`cb-gitlab-completion`, configurable to `"draft"`) handled by [../callback/README.md](../callback/README.md); already-imported `source=gitlab` items resolve the same default callback on completion.

## Priority

Default conversion from GitLab labels. A project may override it in its intake guide (`paths.intake_guide`).

| GitLab label | Priority |
| --- | --- |
| `优先级：紧急` / `P0` / `urgent` | P0 |
| `优先级：高` / `P1` / `high` | P1 |
| `优先级：中` / `P2` / `medium` | P2 |
| `优先级：低` / `P3` / `low` | P3 |
