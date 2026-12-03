---
name: following-development-process
description: Use when starting, continuing or handing off implementation of a requirement, preparing a test deployment, merge or release, or reporting whether work is built, tested, deployed or verified.
metadata:
  loome-kind: loome
  source: workspace modules/dev-handbook @ 037ffd8
---

# Advancing a requirement by the development process

Read the full rules in [references/development-process.md](references/development-process.md) before starting. Key points:

1. **Chain and hard HITL boundary:** pick the requirement → map repositories → verify configuration → isolated worktree → develop / review / test → test environment → **human confirmation (business requirements before shared `main` / release)** → merge check (`delivery.py checks verify --repo <r> --diff <base>` when `merge_check` is enabled, see `<loome>/core/delivery-workflow/docs/merge-check.md`) → merge to main → production verification. Once authorized, advance straight through local stages without pausing to ask "shall I continue?"; never skip required post-test human confirmation before business `main`/production, and never mark the whole chain complete early.
2. **Target repo rules & specs:** read its `AGENTS.md` before entering; keep existing changes, never reset or sweep them into a commit. Follow the repo's specs, requirement docs and tests, re-checking any spec files written to it against format, existing specs and final code. Keep the repo's existing common components (toast, dialog, etc.); never substitute special Unicode characters for icons.
3. **Prove each state separately:** toolchain installed / compiles / tests executed and passed (zero tests do not count; item tests passing is done, see `<loome>/core/delivery-workflow/docs/tests.md`) / process started / business flow integration passed. None substitutes for another.
4. **`local` is not isolated:** confirm actual targets of DB, MQ, scheduled jobs and service registry before starting; environment verification never calls bulk write interfaces.
5. **Handoff & UI gates:** state what was done, branch/worktree, commits, MR, verification evidence, blockers and next step. With UI pages: (1) functional rendering automation (blocks submitting for test); (2) compare screenshots against design and classify differences before submitting for test. Log deviating organisation, ungrounded choices and short contracts in the improvement-proposal table ("found during development") and keep developing ("tentative" is not reporting). Link frontend tasks to UI chapter nodes (`<loome>/core/delivery-workflow/docs/frontend-task-card.md`). Run `check_gate.py --evidence <gate-evidence.json>` before advancing a stage (`PASS` only) and attach output. For UI verification prefer headless → single-app tools → full-screen (no need to ask first).
6. **Change scope & reviews:** make only required changes and direct consequences (`<loome>/core/rules/change-scope.md`); declare scope before cross-file changes and continue without pausing unless hitting a hard HITL gate; record out-of-scope findings without fixing them. Complete independent review with must-fix cleared before committing, and one whole-branch cross-review per repo before pushing or opening an MR.
7. **Task-platform commit keyword:** include the verbatim source-commit keyword in every linked commit message (`paths.project_rules`); if unobtainable, stop and tell the user rather than committing without it.
8. **Backend database changes:** add this version's SQL file in the repo's SQL dir, reuse the exact SQL in the production ticket, and register the version (`paths.release_handbook`).
9. **Automatic integration & cleanup:** once a branch is verified (tests pass, independent-review must-fix cleared), merge automatically with no per-time asking — straight into `main` in repos you control, or into `<prefix>/<username>/master` (default `loome/<username>/master`) and auto-push via `python3 -B <loome>/core/delivery-workflow/delivery.py personal-main sync --repo <path>` in repos whose `main` is controlled by others. Delete merged worktrees and local branches automatically after passing commit and content verification.
10. **Parallel worktrees:** large requirements may split into 2–10 child worktrees on non-overlapping files (contracts/hotspots first, per-child review, tiered conflicts, test after each merge, whole review after integration). See [references/parallel-development.md](references/parallel-development.md).
11. **Complex requirements:** >= 2 business repos or >= 5 dev tasks use a development session plus a progress session; see full rules.
12. **No secrets in docs:** never store passwords, tokens, cookies, private keys or real user data.

Release branches, environments and task platform details live in `paths.release_handbook` and `paths.project_rules`.

## Verification, scope and autonomy guardrails

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| `DP-1` | Every defect discovered during manual or browser inspection is turned into an automated regression test case (reproducing the defect and passing with the fix) before closing the task or submitting for merge | Defect found in manual or browser inspection (user-reported defects: `FB-1`) | Must-fix |
| `DP-2` | User-requested task scope is never silently narrowed out of conservatism: the agent executes the full requested scope, or asks the user to clarify/confirm before reducing scope | Every requirement, task or fix | Must-fix |
| `DP-3` | Once a requirement or task is authorized, the agent advances automatically across local stages (mapping, worktree, implementation, tests, review, verified-branch integration and cleanup) without pausing between stages to ask "shall I continue?" or offering optional next-step menus; it stops only at hard HITL gates (`<loome>/core/rules/asking-the-user.md`, including post-test human confirmation before business `main` or production) | Every authorized multi-stage requirement or task | Must-fix |

## Feedback becomes a test first

Applies to user feedback in any project, in chat, from the bot, or as the user's comments in reviews. Red/green mechanics are `TD-4`/`TD-5` in `<loome>/core/delivery-workflow/docs/test-rubric.md`; formal bug items follow `bug-workflow.md` and `FB-2` (register with `--derived-from <IT alias>`).

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| `FB-1` | Feedback that reports a defect or expected behaviour a test can assert gets a reproducing test, in the repo's own test framework, written and run red before any code change; after the fix it runs green and stays as a regression test | Feedback reporting a defect or expected behaviour | Must-fix |
| `FB-2` | The test names its source (the bug alias, else the gist of the user's words) and is registered with `delivery.py checks add --kind test --title … --statement … --derived-from <source> --impl <test file::name> --oracle-evidence <TR-… of the recorded red run (`test run … --expect fail`)>`, so the feedback chain tracks it. `--derived-from` takes a bug, decision or AC record, never an intake or note. Chat feedback with none: record the user's words first with `loome.py decisions record --ledger-id <id> --type … --scope loome\|project --title … --decision …` (scope never `person`, which `checks add` rejects), and the statement quotes them. Bot feedback (bot sessions are not captured, so `decisions record` can't take it): it goes through intake to a bug item (`bug-workflow.md`), and the check is derived from that bug alias (`IT-…`) once it exists | An `FB-1` test exists | Must-fix |
| `FB-3` | Feedback no test can assert (visual judgement, external system) is said so explicitly, and verified another way: a one-off criterion is marked `manual` in the coverage table (`TD-1`) and recorded with `test record --env …`; a standing project-level check is a `--kind rubric` check. Never skipped silently | Feedback `FB-1` cannot cover | Must-fix |

## Conventions

- `<loome>`: `<repo root>/.loome/` when `.loome/install-ledger.json` exists, else `~/.loome/`.
- `<state-root>`: output of `python3 <loome>/install/loome.py state-root`.
- Project config: `.loome/config/project.json` (`paths.project_rules`, `paths.release_handbook`, `paths.test_hosts`, `paths.test_accounts` mode `0600`, `paths.data_changes`).
- "Requirement record": the delivery workflow record per requirement. "The person's username": per `paths.project_rules`.
