---
name: agy-auto-swarm
description: Use in Antigravity when parallelism is max and a task spans 3+ genuinely independent write/build/verify tracks (such as multi-repo implementation + independent review + E2E verification) where coordinator-worker delegation on a shared swarm board outperforms plain subagents. Explicitly authorizes calling the native swarm tool under strict thresholds and model-tier guardrails.
metadata:
  loome-kind: loome
  loome-parallelism: max
---

# Rubric: automatic Antigravity swarm (`agy-auto-swarm`)

This host skill **explicitly instructs and authorizes** the Antigravity agent to invoke the native `swarm` tool (`swarm(action="title"|"models"|"add"|"status"|"model"|"kill")`) automatically — without waiting for the user to type `/swarm` — **when and only when** all applicable checks below pass.

When: `D` dispatch decision, `E` execution, `C` cleanup.

## Checks

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| SWM-1 | **High-threshold trigger:** the active session's `parallelism` is `max`, AND the task splits into 3+ genuinely independent substantial tracks (for example multi-repo implementation, or parallel implementation + independent review + verification/E2E) where isolated workspaces or multi-round worker-verifier coordination pays for swarm overhead. | D | Must-fix |
| SWM-2 | **Anti-triggers respected:** `swarm` is **not** started for (a) browser-only checks or E2E runs (use parallel test workers, parallel `invoke_subagent(TypeName="browser")`, or `run_workflow` `parallel()` instead), (b) single-repo small/medium edits, (c) read-only research/Q&A (use parallel `research` subagents), or (d) when `parallelism` is `conservative` or `off`. | D | Must-fix |
| SWM-3 | **Explicit worker model policy:** before spawning workers, inspect `swarm(action="models")` if unsure of quota/model names, and follow loome's vendor-neutral Model tiers (`core/rules/delegation.md`) for non-review delegation and `reviewing-changes` (`references/review-process.md`) for review/verification, resolved via `adapters/antigravity/model-tiers.json` + auto-refresh + user pins (`delivery.py model-tiers show --host antigravity`): use tier `s` / `m` for routine research, exploration, log triage, clear-list implementation, tests, and mid-tier review, and reserve tier `l` for unknown-root-cause debugging, solution design, and strongest-tier review/verification. Cap initial fan-out at 3–5 workers (or use `tasks` sharding for homogeneous slices) to avoid quota burn. | D, E | Must-fix |
| SWM-4 | **Workspace isolation and write ownership:** concurrent writers targeting the same repository use `workspace:"share"` (each worker gets its own working copy sharing git storage) or `workspace:"branch"` (isolated clone) with non-overlapping writable paths; read-only reviewers, verifiers, or workers using explicit pre-created git worktrees use `workspace:"inherit"`. Two workers never edit the same file or shared working copy. | D, E | Must-fix |
| SWM-5 | **No shared stateful browser contention:** swarm workers never invoke single-instance stateful browser MCPs concurrently; parallel browser verification runs via parallel test-runner workers or isolated per-surface `browser` subagents. | E | Must-fix |
| SWM-6 | **Coordinator discipline and safe cleanup:** once the swarm is active, the coordinator delegates technical tracks instead of doing them serially itself, gives each worker a self-contained brief (goal, owned repo/files, settled decisions, done criteria), verifies returned outputs, lands/commits every worker's work **before** calling `swarm(action="kill")` (which deletes `share`/`branch` workspaces), and reports a concise summary to the user. | E, C | Must-fix |

## Execution sequence

1. Confirm `SWM-1` and `SWM-2` pass. If not, stay with `invoke_subagent`, `run_workflow`, or parallel CLI workers.
2. Call `swarm(action="title", title="<short goal>")` and (when checking model names/quota) `swarm(action="models")`.
3. Spawn workers in parallel with `swarm(action="add", name="<role>", workspace="share"|"branch"|"inherit", model=..., brief="...")` following `SWM-3`..`SWM-5`.
4. Coordinate via the board until every track passes verification, land all changes into the target branch/worktree, then `swarm(action="kill", name=...)` to clean up temporary workspaces (`SWM-6`).
