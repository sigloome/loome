# TAPD completion callback

Handles automatic completion callbacks for TAPD bugs, stories, and tasks (`source=tapd`).

## Behavior

- **Auto-attach on intake**: `adapters/tapd/intake/hooks.py` parses `story:<ID>`, `bug:<ID>`, `task:<ID>`, `tapd:<workspace_id>:<type>:<ID>`, or TAPD URLs and attaches `cb-tapd-completion` with `mode: "draft"` and `trust_zone: "internal_git"`.
- **Retro-resolution**: Already-imported `source=tapd` items without a stored callback still resolve the default completion callback dynamically when a completion/acceptance/release event fires (inheriting `workspace_id` from linked iteration `external_refs` or URLs when available).
- **Draft-only by default**: `handler.py:prepare_completion` renders a completion comment (summary, verification evidence, MR/branch/commit info) plus a `status_check` recommendation (bug -> `resolved` + tester assignment; task -> `done`; story -> workflow-checked `developing`/`resolved`/`done`) and stores a pending draft in `core/handoff/drafts.py`. No external write happens automatically.
- **Confirmed delivery**: After human review, `handler.py:deliver(draft, client=...)` (also exposed via `adapters/tapd/handoff/sender.py:send`) posts the comment (`create_comments`) and optionally applies approved status/owner updates (`update_bug` or `update_story_or_task`).
