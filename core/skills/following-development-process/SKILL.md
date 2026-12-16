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

1. **Chain and hard HITL boundary:** pick the requirement → map repositories → verify configuration → isolated worktree → develop / review / test → test environment → **acceptance, by a person or by loome per the review gate (`<loome>/core/delivery-workflow/docs/stages.md`, "Review gate")** → merge check (`delivery.py checks verify --repo <r> --diff <base>` when `merge_check` is enabled, see `<loome>/core/delivery-workflow/docs/merge-check.md`) → merge to main → production verification. Once authorized, advance straight through local stages without pausing to ask "shall I continue?"; never skip the acceptance the review gate asks for, and an `auto` acceptance does not authorize merging into a shared business `main` or releasing; and never mark the whole chain complete early.
2. **Target repo rules & specs:** read its `AGENTS.md` before entering; keep existing changes, never reset or sweep them into a commit. Follow the repo's specs, requirement docs and tests, re-checking any spec files written to it against format, existing specs and final code. Keep the repo's existing common components (toast, dialog, etc.); never substitute special Unicode characters for icons.
3. **Prove each state separately:** toolchain installed / compiles / tests executed and passed (zero tests do not count; item tests passing is done, see `<loome>/core/delivery-workflow/docs/tests.md`) / process started / business flow integration passed. None substitutes for another.
4. **`local` is not isolated:** confirm actual targets of DB, MQ, scheduled jobs and service registry before starting; environment verification never calls bulk write interfaces.
5. **Handoff & UI gates:** state what was done, branch/worktree, commits, MR, verification evidence, blockers and next step. With UI pages: (1) functional rendering automation (blocks submitting for test); (2) compare screenshots against design and classify differences before submitting for test. Log deviating organisation, ungrounded choices and short contracts in the improvement-proposal table ("found during development") and keep developing ("tentative" is not reporting). Link frontend tasks to UI chapter nodes (`<loome>/core/delivery-workflow/docs/frontend-task-card.md`). Run `delivery.py gate check --evidence <gate-evidence.json>` (the commit hook has its own relaxed entry) before advancing a stage (`PASS` only) and attach output. For UI verification prefer headless → single-app tools → full-screen (no need to ask first).
6. **Change scope & reviews:** make only required changes and direct consequences (`<loome>/core/rules/change-scope.md`); declare scope before cross-file changes and continue without pausing unless hitting a hard HITL gate; record out-of-scope findings without fixing them. Behaviour the requirement and recorded decisions leave unspecified keeps its existing behaviour, cited (`EB-1`..`EB-3`); before designing something new, look for existing logic and reuse it where possible (`EB-4`). Before committing, review the diff against each relevant in-force decision one by one (`DR-1`..`DR-4` in `reviewing-changes`), complete independent review with must-fix cleared, and one whole-branch cross-review per repo before pushing or opening an MR.
7. **Task-platform commit keyword:** include the verbatim source-commit keyword in every linked commit message (`paths.project_rules`); if unobtainable, stop and tell the user rather than committing without it.
8. **Backend database changes:** add this version's SQL file in the repo's SQL dir, reuse the exact SQL in the production ticket, and register the version (`paths.release_handbook`).
9. **Automatic integration & cleanup:** once a branch is verified (tests pass, independent-review must-fix cleared), merge automatically with no per-time asking — straight into `main` in repos you control (loome: `delivery.py self-apply`, safety paths included), or into `<prefix>/<username>/master` (default `loome/<username>/master`) and auto-push via `python3 -B <loome>/core/delivery-workflow/delivery.py personal-main sync --repo <path>` in repos whose `main` is controlled by others. Fast-forward locally with `git fetch . <branch>:main` (`git merge --ff-only` when `main` is checked out), merge several branches before pushing once, and delete merged worktrees and local branches (`git worktree remove`, `git branch -d`, no force) automatically after passing commit and content verification.
10. **Parallel worktrees:** large requirements may split into 2–10 child worktrees on non-overlapping files (contracts/hotspots first, per-child review, tiered conflicts, test after each merge, whole review after integration). See [references/parallel-development.md](references/parallel-development.md).
11. **Complex requirements:** >= 2 business repos or >= 5 dev tasks use a development session plus a progress session; see full rules.
12. **No secrets in docs:** never store passwords, tokens, cookies, private keys or real user data.

Release branches, environments and task platform details live in `paths.release_handbook` and `paths.project_rules`.

## Verification, scope and autonomy guardrails

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| DP-4 | Apply IS-1..4 and `<loome>/core/delivery-workflow/docs/speed-rubric.md` from planning to acceptance. | Every item | Must-fix |
| `DP-1` | Every defect discovered during manual or browser inspection is turned into an automated regression test case (reproducing the defect and passing with the fix) before closing the task or submitting for merge | Defect found in manual or browser inspection (user-reported defects: `FB-1`) | Must-fix |
| `DP-2` | User-requested task scope is never silently narrowed out of conservatism: the agent executes the full requested scope, or asks the user to clarify/confirm before reducing scope | Every requirement, task or fix | Must-fix |
| `DP-3` | Once a requirement or task is authorized, the agent advances automatically across local stages (mapping, worktree, implementation, tests, review, verified-branch integration and cleanup) without pausing between stages to ask "shall I continue?" or offering optional next-step menus; it stops only at hard HITL gates (`<loome>/core/rules/asking-the-user.md`, including human acceptance where the review gate is `required`, and authorization for a shared business `main` or production) | Every authorized multi-stage requirement or task | Must-fix |

## Feedback becomes a test first

[FB-1..3 and SP-F](references/feedback-test-first.md) require registered red/green checks for testable feedback and agent verification otherwise. For grouped walkthroughs use `handling-walkthrough-feedback`.

## Conventions

- `<loome>`: `<repo root>/.loome/` when `.loome/install-ledger.json` exists, else `~/.loome/`.
- `<state-root>`: output of `python3 <loome>/install/loome.py state-root`.
- Project config: `.loome/config/project.json` (`paths.project_rules`, `paths.release_handbook`, `paths.test_hosts`, `paths.test_accounts` mode `0600`, `paths.data_changes`).
- "Requirement record": the delivery workflow record per requirement. "The person's username": per `paths.project_rules`.
