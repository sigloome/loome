---
name: session-close
description: Check whether the current session still has anything waiting on the user or running in the background, decide if it is safe to close, and close or archive it cleanly across hosts. Use when the user asks "这个 session 还有什么要我做的吗", "可以关了吗", "没有要我做的就直接关掉", "这个会话能关吗", "归档这个会话", "can I close this session", "anything left for me here", or invokes /session-close. Not for closing other sessions (use session-cleanup).
metadata:
  loome-kind: loome
---

# Session Close Check

Audit the **current session** for pending user actions, running background work, and unsaved state. Keep the session open and report clearly if any blocker remains; close or archive it cleanly using the active host adapter(s) only when all checks pass.

`<loome>` is the loome install in use: `<repo root>/.loome/` when the repo has a repo-level install (`.loome/install-ledger.json` exists), otherwise `~/.loome/`.

## Rubric

When: `Always` every close check, `Code` when this session edited a repository or worktree, `External` when this session started an external job, `Blocker` when any audit check fails or is ambiguous, `Clean` when all audit checks pass.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| SC-1 | Pending user actions and open bound work items are audited: conversation is checked for unanswered questions, pending approvals (merge, push, release, external writes), manual verification, or unconfirmed offers, and any bound loome work item (`python3 -B <loome>/core/delivery-workflow/delivery.py stops report` or active session checkpoint) is not `working`, `delegated`, `failed`, or `blocked` and has no unmet acceptance criteria | Always | Must-fix |
| SC-2 | Active background execution is audited: no running subagents, background shell tasks, active timers/schedules, active swarm workers, or unattended child workers/terminals started by this session remain | Always | Must-fix |
| SC-3 | Every repository or worktree modified by this session is clean: `git status --porcelain` shows no uncommitted/untracked session work and `git rev-list --count @{u}..HEAD` shows no unpushed commits not intentionally left local; when no upstream tracking ref is configured (`@{u}` fails), check unmerged commits against the default branch or report "no upstream configured" (ignoring pre-existing unrelated dirty files and other worktrees) | Code | Must-fix |
| SC-4 | In-flight external jobs (CI pipelines, deployments, remote jobs) triggered by this session with a follow-up commitment have already completed with no promised handoff left open | External | Must-fix |
| SC-5 | `<loome>/adapters/<host>/session_lifecycle/guide.md` is read for every active host environment (including both outer terminal/workbench host and inner agent runtime when nested) before inspecting host sessions or executing close actions | Always | Must-fix |
| SC-6 | If any check in SC-1..SC-4 fails or status is ambiguous, the session stays open and the reply states concisely **Need from you** (concrete actions/decisions, or `None` if only background jobs block) and **Why it cannot close yet** (exact blockers and what clears them) | Blocker | Must-fix |
| SC-7 | Only when all four audit areas pass, reversible UI-clearing close/archive actions from the active host guide(s) are run and verified (exit code `0` / HTTP `200`) before claiming closed; when a host exposes no programmatic close API or returns unsupported/404, clean status and the exact manual UI close step are reported honestly | Clean | Must-fix |
| SC-8 | Hard safety guardrails are upheld: never delete worktrees, never permanently delete conversation history or project data, never send blind OS/GUI close hotkeys or click window chrome, and never close when uncertain | Always | Must-fix |

## Readiness Audit

Before running host-specific inspection or close commands, read `<loome>/adapters/<host>/session_lifecycle/guide.md` for every active host environment (`SC-5`).

1. **Pending user actions (HITL / bound work items)** — Check the conversation for unanswered questions, pending approvals, or unconfirmed next steps. When loome is active, run `python3 -B <loome>/core/delivery-workflow/delivery.py stops report` (and check any checkpoint referenced in the session) to confirm no owned work item remains open.
2. **Active background execution** — Check subagents, background tasks, timers, swarm workers, and any host-managed child workers or terminals listed in the active host guide.
3. **Repository and worktree cleanliness** — Only for repos/worktrees touched in this session, check `git -C <path> status --porcelain` and `git -C <path> rev-list --count @{u}..HEAD`. If `@{u}` fails because no upstream tracking ref is configured, check `git -C <path> rev-list --count <default-branch>..HEAD` for unmerged local commits or report `"no upstream configured"`. Ignore unrelated pre-existing dirty files and unrelated worktrees.
4. **In-flight external jobs** — Confirm any CI, deploy, or remote job this session promised to monitor or hand off after completion has finished.

## Decision & Action

### Case A — Keep open (blocker or uncertain)

Do **not** close or archive the session. Reply concisely with two sections:

1. **Need from you**: concrete action/decision items required from the user (or `None` if only background execution blocks).
2. **Why it cannot close yet**: exact open items and what will clear them.

### Case B — Safe to close (SC-1..SC-4 clean)

1. Report the clean audit summary briefly, then execute the reversible close/archive action(s) from the active host guide(s) already read at the start of the audit, checking exit code `0` or explicit HTTP `200`.
2. If the host exposes no programmatic close/archive endpoint (or returns `404` / unsupported), do **not** claim it was closed or archived; state that all checks passed and give the exact manual UI close step.

## Hard Safety Guardrails

- **Never delete worktrees or conversation history**: always prefer reversible close/archive actions over deletion.
- **Never send blind OS/GUI hotkeys or click UI chrome**: user focus may have moved to another tab or window.
- **Never claim a close/archive succeeded without verified exit `0` / HTTP `200`**.
- **Never close when uncertain**: keep the session open and explain what could not be verified.
