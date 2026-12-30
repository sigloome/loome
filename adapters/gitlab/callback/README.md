# GitLab completion callback

Handles automatic completion callbacks for GitLab issues (`source=gitlab`).

## Behavior

- **Auto-attach on intake**: `adapters/gitlab/intake/hooks.py` parses `<project_path>#<iid>` (or a GitLab issue URL) and attaches `cb-gitlab-completion` with `mode: "auto"` (configurable to `"draft"`) and `trust_zone: "internal_git"`.
- **Retro-resolution**: Already-imported `source=gitlab` items without a stored callback still resolve the default completion callback dynamically when a completion/acceptance/release event fires.
- **G1+G2+G4 gated auto-delivery**: `handler.py:prepare_completion` renders a Markdown comment (summary, verification evidence, MR/branch links) plus a `status_check` recommendation (`current_status`, `suggested_status`, `suggested_assignee`, `status_reason`, `proposed_updates`) and always creates a G1/G2-checked draft in `core/handoff/drafts.py` first. When `mode == "auto"` and G1 secret scan, G2 allowlist/verified-origin, and non-`public_oss` checks pass, `callbacks.py` auto-delivers via `send_draft(..., confirm=True, sha256=...)` (recording a G4 idempotent receipt in `sent.jsonl`). When no live client or GitLab REST credentials are configured, the draft stays `pending` (`auto_deliver_deferred: "no_live_client"`) for `callbacks backfill --apply` or agent MCP flush.
- **Transport**: `adapters/gitlab/handoff/sender.py:send` supports injected MCP/custom clients (`client=...`) as well as live GitLab REST API v4 when `GITLAB_TOKEN` / `GITLAB_PERSONAL_ACCESS_TOKEN` and host URL (`GITLAB_API_URL` / `GITLAB_URL` / issue URL) are configured.
