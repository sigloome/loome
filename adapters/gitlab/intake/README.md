# GitLab intake channel

The GitLab channel for [`triaging-intake`](../../../core/skills/triaging-intake/SKILL.md). Intake rules are in [intake.md](../../../core/delivery-workflow/docs/intake.md); [channel.json](channel.json) declares this source and its automatic collector ([collect.py](collect.py)) to the intake tool.

| Field | Value |
| --- | --- |
| `source` | `gitlab` |
| `ref` | `<project_path>#<iid>` (for example, `group/project#42`) |
| `received_at` | `created_at` |
| `due` | `due_date` (only when present) |
| `requester` | `author.username` |
| `assignee` | `assignees[].username` (confirmed against `owner`) |
| `kind` | `bug` when `bug` label is present; `improvement` when `improvement` or `enhancement` label is present; otherwise `feature` |
| `priority` | converted from GitLab priority labels (below), passed as `--priority` |

## Collect

### Automatic (`collect.py` & `delivery.py work-item collect`)

`delivery.py work-item collect [--source gitlab] [--dry-run] [--no-sync]` runs [collect.py](collect.py) for the configured `owner` in `intake-rules.json`:

1. Queries open issues assigned to `owner` via read-only `glab api` (`issues?assignee_username=<owner>&scope=all&state=opened&per_page=100`, paginating up to 10 pages, with `GLAB_CHECK_UPDATE=false` and `GLAB_SEND_TELEMETRY=false`).
2. Confirms `owner` in `assignees[].username`, builds `<project_path>#<iid>` via `hooks.py:parse_issue_ref`, maps labels/dates/links, skips issues already carrying terminal labels (`已提测待回测`, `已上线`), and feeds candidates into `WorkItems.add(...)` (deduplicating by `(source, ref)` and auto-attaching `cb-gitlab-completion` on the linked private `feedback` sidecar).
3. Reconciles local open `source=gitlab` items (`intake`, `ready`) against remote state: if a remote issue is closed, reassigned away from `owner`, or labeled `已提测待回测` / `已上线`, emits an `archive` entry (`remote_closed`, `remote_reassigned`, or `remote_label`) so `work_items.py` archives the local item and `delivery.py` closes any linked open HITL decision cards. `in_progress` items are excluded from silent archive reconciliation, and items archived by remote reconciliation reopen to `intake` if they reappear as active. Transient API errors and malformed responses fail closed (warn and keep the local item open).
4. Returns a non-fatal skip (`glab_unavailable`, `glab_unauthenticated`, etc.) if `glab` is missing or not logged in. `autopilot tick` runs this collector periodically (cooldown `intake_collect_interval_seconds`, default 600s; `intake_collect_enabled: false` disables it).
5. Media attachments referenced in issue descriptions and notes are materialized during reproduction via `adapters/gitlab/intake/media.py:fetch_issue_media` into `<state-root>/attachments/<ref>/` and mounted as read-only directories for the runner.

### Manual / MCP fallback

1. Read open issues assigned to the intake owner via GitLab MCP `list_issues(assignee_username=[owner], scope="all", state="opened")`. Prefer `list_issues` with `assignee_username` and `scope="all"` over `my_issues`, because `my_issues` can miss cross-project or group issues depending on token and scope.
2. Fetch full issue details with `get_issue` when needed (for example, description, labels, or `due_date`).
3. Add each issue with `delivery.py work-item add --source gitlab --ref <project_path>#<iid>` plus `--title`, `--summary`, `--requester`, `--assignee`, `--kind`, `--received-at`, `--due` (when present), `--priority`, and `--link`. The work-item tool dedupes by `(source, ref)`.

Collecting is strictly read-only: never write back to GitLab during collection. Importing an issue automatically attaches a `mode: "auto"` completion callback (`cb-gitlab-completion`, configurable to `"draft"`) handled by [../callback/README.md](../callback/README.md); already-imported `source=gitlab` items resolve the same default callback on completion.

## Priority

Default conversion from GitLab labels. A project may override it in its intake guide (`paths.intake_guide`).

| GitLab label | Priority |
| --- | --- |
| `优先级：紧急` / `P0` / `urgent` | P0 |
| `优先级：高` / `P1` / `high` | P1 |
| `优先级：中` / `P2` / `medium` | P2 |
| `优先级：低` / `P3` / `low` | P3 |
