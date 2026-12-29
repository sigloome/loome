---
name: session-cleanup
description: Audit other open or unarchived sessions across installed hosts and close or archive unneeded idle ones while keeping the current session and any active or waiting sessions open, to reduce UI clutter. Use when the user asks "把其他不需要的 session 都关掉", "清理一下其他会话", "关掉没用的 tab/session", "archive 其他已完成的会话", "sweep idle sessions", "close other unneeded sessions", or invokes /session-cleanup. Not for checking or closing the current session itself (use session-close).
metadata:
  loome-kind: loome
---

# Clean Up Other Sessions

Inspect **other sessions** across every installed host adapter, keep the current session and any active, waiting, pinned, or uncertain sessions open, and reversibly close or archive unneeded completed ones to reduce UI clutter.

`<loome>` is the loome install in use: `<repo root>/.loome/` when the repo has a repo-level install (`.loome/install-ledger.json` exists), otherwise `~/.loome/`.

## Rubric

When: `Always` every cleanup run, `Unclear` when metadata/title alone does not show completion state, `Authorized` when the user requested cleanup of unneeded sessions, `Live` when candidates are still running interactively or classified as uncertain.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| SL-1 | The current session's identifier(s) from every active host environment are recorded up front and excluded from all candidate lists and close actions | Always | Must-fix |
| SL-2 | `<loome>/adapters/<host>/session_lifecycle/guide.md` is read for every installed host adapter that provides one; open/unarchived sessions are discovered across those hosts and cross-checked with `python3 -B <loome>/core/delivery-workflow/delivery.py stops report` (treating any tracked work item with `stage != "done"` — including `working`, `delegated`, `pending_dispatch`, `failed`, `fixed`, `passed`, `blocked`, plus non-empty `pending`/`remaining`, set `gate`, or open `checkpoints` — as open) and `python3 -B <loome>/core/delivery-workflow/delivery.py hitl list` (or `delivery.py status`) for open HITL gates outside a `blocked` stop checkpoint | Always | Must-fix |
| SL-3 | Inspection of idle sessions whose completion is unclear uses only bounded metadata or short turn digests; raw multi-MB transcripts are never dumped into context | Unclear | Must-fix |
| SL-4 | Every other session is classified into one of three buckets: **Safe to close / archive** (idle/done/exited/settled, not pinned/starred, no open work item or HITL gate, no stranded uncommitted/unpushed worktree edits), **Keep open** (running, waiting on user/approval/verification, pinned/starred unless explicitly included, open work item, or dirty task worktree), or **Uncertain** | Always | Must-fix |
| SL-5 | Only reversible archive or already-exited resource cleanup runs directly on **Safe to close / archive** items when the user authorized cleanup, with exit code `0` / HTTP `200` verified per action; **Keep open** items are untouched | Authorized | Must-fix |
| SL-6 | Live interactive processes, running background agents, and **Uncertain** sessions are never stopped silently; they are presented in a concise table for explicit user confirmation unless already approved | Live | Must-fix |
| SL-7 | The final report groups every discovered other session into **Closed / Archived** (with verified action), **Safe to close manually in UI** (clean sessions whose host UI tab lacks a programmatic close API, listing exact title and workspace), and **Kept open** (with concise reason), never fabricating closure | Always | Must-fix |
| SL-8 | Hard safety guardrails are upheld: never close the current session, never delete worktrees or permanently delete history, never send blind OS/GUI close hotkeys, and default to **Uncertain** (keep open) when unsure | Always | Must-fix |

## Workflow

1. **Record current session identity** — Capture active host session/terminal/thread IDs per each active host's `session_lifecycle/guide.md` and exclude them from all subsequent steps.
2. **Discover across hosts (read-only)** — Read `<loome>/adapters/<host>/session_lifecycle/guide.md` for every installed host adapter that provides it, run each host's read-only discovery command(s), and cross-check `python3 -B <loome>/core/delivery-workflow/delivery.py stops report` (any tracked item with `stage != "done"`, including `working`, `delegated`, `pending_dispatch`, `failed`, `fixed`, `passed`, `blocked`, non-empty `pending`/`remaining`, set `gate`, or open `checkpoints`) plus `python3 -B <loome>/core/delivery-workflow/delivery.py hitl list` (or `delivery.py status`) for open HITL gates outside a `blocked` stop checkpoint. Use bounded digests only when completion is unclear.
3. **Classify** — Sort every non-current session into **Safe to close / archive**, **Keep open**, or **Uncertain**. When status or worktree cleanliness cannot be confirmed cleanly, classify as **Uncertain**.
4. **Execute & confirm** — Execute reversible archive / exited-resource cleanup on verified **Safe to close / archive** items when cleanup is authorized, verifying exit `0` / HTTP `200` on each. Ask before stopping live processes, running background agents, or **Uncertain** items. List clean UI tabs that have no programmatic close API under **Safe to close manually in UI**.
5. **Report** — Present the three grouped sections: **Closed / Archived**, **Safe to close manually in UI** (with exact title and workspace), and **Kept open** (with reason).

## Hard Safety Guardrails

- **Never close the current session** — leave self-closing to `session-close`.
- **Never delete worktrees or permanently destroy history** — use only reversible archive/close actions documented in host guides.
- **Never send blind OS/GUI hotkeys or click UI chrome** — focus may have moved.
- **Default to keeping open** — when in doubt, classify as **Uncertain** and keep open.
