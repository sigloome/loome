---
name: claude-agent-teams
description: Use in Claude Code when parallelism is max and a task spans 3+ genuinely independent coordinated tracks (such as multi-repo implementation + independent review + E2E verification) where peer-to-peer Agent Teams coordination outperforms one-way subagents. Governs thresholds, cost controls, worktree isolation, and clean shutdown.
metadata:
  loome-kind: loome
  loome-parallelism: max
---

# Rubric: automatic Claude Code Agent Teams (`claude-agent-teams`)

When loome runs with `parallelism: max`, it enables `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1` and `teammateMode: "auto"` in Claude Code user settings. This skill governs when the lead session creates an Agent Team instead of plain parallel `Agent` subagents.

When: `D` dispatch decision, `E` execution, `C` cleanup.

## Checks

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| CAT-1 | **High-threshold trigger:** the active session's `parallelism` is `max`, AND the task splits into 3+ genuinely independent substantial tracks that benefit from shared task coordination or direct teammate-to-teammate handoff (for example multi-repo implementation + independent reviewer + verifier). | D | Must-fix |
| CAT-2 | **Anti-triggers respected:** an Agent Team is **not** created for (a) read-only research, Q&A, or one-way code reviews (use parallel `Agent` subagents), (b) uniform bulk file edits across many files (use `/batch`), (c) single-repo small/medium edits, or (d) when `parallelism` is `conservative` or `off`. | D | Must-fix |
| CAT-3 | **Teammate sizing and model discipline:** start with 3–5 teammates maximum; default coding and routine investigation teammates to tier `m:medium` (resolved via `adapters/claude-code/model-tiers.json` and overrides, per loome's delegation rule) unless the user specifies otherwise, keeping tier `l:high` for hard architecture or final verification. | D, E | Must-fix |
| CAT-4 | **Worktree isolation and file ownership:** teammates writing to the same repository work in dedicated git worktrees (or `isolation: "worktree"`) with non-overlapping writable paths; two teammates never edit the same file or shared working checkout concurrently. | D, E | Must-fix |
| CAT-5 | **No shared stateful browser contention:** teammates never call a single-instance stateful browser MCP concurrently; parallel browser verification uses parallel test-runner workers or isolated browser sessions. | E | Must-fix |
| CAT-6 | **Lead verification and clean shutdown:** the lead gives each teammate a self-contained brief (goal, owned repo/files, settled decisions, done criteria), verifies every teammate's deliverable directly, integrates branches before cleaning up worktrees, shuts down all teammates cleanly, and reports a concise summary. | E, C | Must-fix |

## Execution sequence

1. Confirm `CAT-1` and `CAT-2` pass. If not, stay with parallel `Agent` calls (with `isolation: "worktree"` for concurrent writers) or `/batch`.
2. Create the team with 3–5 focused teammates following `CAT-3`..`CAT-5`, each with non-overlapping ownership and clear completion criteria.
3. Monitor the shared task list, resolve cross-track blockers, verify outputs directly, integrate changes, and shut down teammates cleanly (`CAT-6`).
