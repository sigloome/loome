---
name: following-development-process
description: Use for development, test or regression requests and delegated sessions, including device and UI tests, test-only reports, repairs, retesting, test deployment, merge and release. For status alone use controlling-flows.
metadata:
  loome-kind: loome
  source: workspace modules/dev-handbook @ 037ffd8
---

# Advancing a requirement by the development process

**SF-1 (must for development and testing).** Before work or delegation, [register the task and its owner](references/development-process.md#session-ownership) with `stops track`. Follow SF-2 through SF-5 for failures, retesting, evidence and hard gates. Skip ordinary questions and status checks.

Read the full rules in [references/development-process.md](references/development-process.md) before starting. Key points:

1. **Chain & HITL:** pick requirement → map repos → verify config → isolated worktree → develop/review/test → test env → **acceptance (`<loome>/core/delivery-workflow/docs/stages.md`)** → merge check (`delivery.py checks verify --repo <r> --diff <base>`, see `docs/merge-check.md`) → pre-release → merge → prod verify. Advance automatically across local stages without asking "shall I continue?"; stop only at hard HITL gates (`auto` acceptance never authorizes shared `main` merge or release).
2. **Repo rules & specs:** read `AGENTS.md` first; preserve existing changes. Follow repo specs, tests and common components (never substitute Unicode chars for icons).
3. **Prove each state separately:** installed / compiles / tests run and passed (`<loome>/core/delivery-workflow/docs/tests.md`) / process started / integration passed.
4. **`local` is not isolated:** confirm DB, MQ, jobs and registry targets before starting; never call bulk writes to verify env.
5. **Handoff & UI gates:** report changes, branch/worktree, commits, MR, evidence, blockers and next step. With UI: run functional rendering automation and compare screenshots against design; log deviations in the proposal table; link frontend tasks to UI nodes (`<loome>/core/delivery-workflow/docs/frontend-task-card.md`). Run `check_gate.py --evidence <gate-evidence.json>` (`PASS` only). Prefer headless → single-app → full-screen UI checks.
6. **Scope & reviews:** only needed changes (`<loome>/core/rules/change-scope.md`); declare scope before cross-file edits; record out-of-scope findings without fixing. Keep unspecified behaviour (`EB-1`..`EB-4`). Check in-force decisions (`DR-1`..`DR-4`), independent review (must-fix cleared), and whole-branch cross-review per repo before push/MR.
7. **Task keyword:** include the verbatim source-commit keyword (`paths.project_rules`); stop and ask if unobtainable.
8. **DB changes:** add version SQL in the repo SQL dir, reuse it in the prod ticket, and register the version (`paths.release_handbook`).
9. **Integration & cleanup:** once verified (tests pass, must-fix cleared), merge without asking — controlled repos into `main` (loome: `delivery.py self-apply`, safety paths included), or `<prefix>/<username>/master` (default `loome/<username>/master`) via `python3 -B <loome>/core/delivery-workflow/delivery.py personal-main sync --repo <path>`. Fast-forward, push once, remove merged worktrees/branches (no force). Shared branches: [DP-5..8](references/development-process.md#shared-development-branches).
10. **Parallel & complex:** 2–10 child worktrees for large non-overlapping work ([references/parallel-development.md](references/parallel-development.md)). >= 2 repos or >= 5 tasks use separate dev and progress sessions.
11. **No secrets in docs:** never store passwords, tokens, cookies, private keys or real user data.

Release branches, environments and task platform details live in `paths.release_handbook` and `paths.project_rules`.

## Verification, scope and autonomy guardrails

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| DP-4 | Apply IS-1..4 and `<loome>/core/delivery-workflow/docs/speed-rubric.md` from planning to acceptance. | Every item | Must-fix |
| `DP-1` | Every defect discovered during manual or browser inspection is turned into an automated regression test case (reproducing the defect and passing with the fix) before closing the task or submitting for merge | Defect found in manual or browser inspection (user-reported defects: `FB-1`) | Must-fix |
| `DP-2` | User-requested task scope is never silently narrowed out of conservatism: the agent executes the full requested scope, or asks the user to clarify/confirm before reducing scope | Every requirement, task or fix | Must-fix |
| `DP-3` | Once a requirement or task is authorized, the agent advances automatically across local stages (mapping, worktree, implementation, tests, review, verified-branch integration and cleanup) without pausing between stages to ask "shall I continue?" or offering optional next-step menus; it stops only at hard HITL gates (`<loome>/core/rules/asking-the-user.md`, including human acceptance where the review gate is `required`, and authorization for a shared business `main` or production) | Every authorized multi-stage requirement or task | Must-fix |
| `DP-9` | Before merge/release run `delivery.py gate pre-release <work-item>`: open `blocks_release` blocks `released`/`completed`; `blocks_completion` warns on `released`, blocks `completed`; surface `warns_release` and unconfirmed modes | Merge & release | Must-fix |
| `DP-10` | For diffs adding external domains, environment variables/secrets, async telemetry, cutover DML/migrations, or temporary tables/paths needing cleanup: if independent scheduling, external reply, separate release, or post-release day is needed, create a `work_item` (`blocks_release`, `depends_on`+`blocks_completion`, or `depends_on`+`derived_from`+`unblock_delay`); else add to `release-checks.json` (`when: pre_release\|post_deploy`) | Release/post-deploy follow-ups | Must-fix |

## Feedback becomes a test first

[FB-1..3 and SP-F](references/feedback-test-first.md) require registered red/green checks for testable feedback and agent verification otherwise. For grouped walkthroughs use `handling-walkthrough-feedback`.

## Conventions

- `<loome>`: `<repo root>/.loome/` when `.loome/install-ledger.json` exists, else `~/.loome/`.
- `<state-root>`: output of `python3 <loome>/install/loome.py state-root`.
- Project config: `.loome/config/project.json` (`paths.project_rules`, `paths.release_handbook`, `paths.test_hosts`, `paths.test_accounts` mode `0600`, `paths.data_changes`).
- "Requirement record": the delivery workflow record per requirement. "The person's username": per `paths.project_rules`.
