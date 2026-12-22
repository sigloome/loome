# GitLab completion callback

Handles automatic completion callbacks for GitLab issues (`source=gitlab`).

## Behavior

- **Auto-attach on intake**: `adapters/gitlab/intake/hooks.py` parses `<project_path>#<iid>` (or a GitLab issue URL) and attaches `cb-gitlab-completion` with `mode: "draft"` and `trust_zone: "internal_git"`.
- **Retro-resolution**: Already-imported `source=gitlab` items without a stored callback still resolve the default completion callback dynamically when a completion/acceptance/release event fires.
- **Draft-only by default**: `handler.py:prepare_completion` renders a Markdown comment (summary, verification evidence, MR/branch links) plus a `status_check` recommendation (`current_status`, `suggested_status`, `suggested_assignee`, `status_reason`, `proposed_updates`) and stores a pending draft in `core/handoff/drafts.py`. No external write happens automatically.
- **Confirmed delivery**: After human review, `handler.py:deliver(draft, client=...)` (also exposed via `adapters/gitlab/handoff/sender.py:send`) posts the issue note (`create_issue_note`) and optionally applies approved state/label/assignee updates (`update_issue`).
