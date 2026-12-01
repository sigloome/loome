---
name: following-development-process
description: Use when starting, continuing or handing off implementation of a requirement, preparing a test deployment, merge or release, or reporting whether work is built, tested, deployed or verified.
metadata:
  loome-kind: loome
  source: workspace modules/dev-handbook @ 037ffd8
---

# Advancing a requirement by the development process

Read the full rules in `references/development-process.md` before starting. Key points:

1. Chain: pick the requirement → map repositories → verify configuration → isolated worktree → develop / review / test → test environment → **human confirmation** → merge check (`delivery.py checks verify --repo <r> --diff <base>` when `merge_check` is enabled, see `<loome>/core/delivery-workflow/docs/merge-check.md`) → merge to main → production verification. Never skip human confirmation, and never mark the whole chain complete early.
2. Before entering a business repository, read its `AGENTS.md`; keep existing changes, never reset them or pull them into a commit automatically. Design and develop in line with the target repository's own specs, requirement docs and tests; when spec files are written into the target repository, re-check them against that repository's format, existing specs and the final code (see "Follow the target repository's specs and tests" in the full rules). When a common component (toast, dialog, etc.) differs from the design, keep the repository's existing component; do not substitute special Unicode characters for icons.
3. Prove each state separately: toolchain installed / compiles / tests executed and passed (zero tests do not count; the item's own tests passing is its definition of done, see `<loome>/core/delivery-workflow/docs/tests.md` and its rubric) / process started / business flow integration passed. None substitutes for another.
4. `local` does not mean isolated: before starting, confirm the actual targets of the database, MQ, scheduled jobs and service registry; environment verification never calls bulk write interfaces.
5. A handoff states: what was done, branch and worktree, commits, MR, verification evidence, blockers and next step. When there are pages, verification has two levels: (1) functional rendering automation (blocks submitting for test); (2) before submitting for test, compare the screenshots from (1) against the design and classify the differences; an incomplete comparison cannot be submitted for test. Page organisation that deviates, choices with no design basis, and contracts that fall short are all written into the improvement-proposal table (marked "found during development") and development continues; "tentative" is not reporting. Frontend tasks link the UI chapter nodes through the frontend task card template (`references/frontend-task-card.md` of the `development-workflow` skill), and acceptance reads "compare against xxx". Before advancing a stage (plan, verification, submit for test), run `check_gate.py --evidence <gate-evidence.json of this direction or the integration branch>`; advance only on `PASS`, and attach the output to the handoff and report. For UI verification use headless methods first, then tools that drive one named app without taking the screen (e.g. computer-use `app_*`), and full-screen last (no need to ask first). See "Verification and delivery" in the full rules.
6. Change scope: make only the changes the requirement needs and their direct consequences; no drive-by refactoring, no design for imagined requirements; declare the scope (files, the requirement point each serves, what will not be done) before cross-file changes, and only record out-of-scope findings. Details in `<loome>/core/rules/change-scope.md`. Before committing, complete an independent-Agent review under the project's review standard with must-fix items cleared. Before pushing or opening an MR, run one more cross-review of the whole branch in each repository (e.g. a host's built-in code-review command such as Claude Code `/code-review high`), must-fix items cleared.
7. If the project's task platform defines a source-commit keyword for work items, include it verbatim in every commit message; never commit without it, and if it cannot be obtained, stop and tell the user. How to obtain it is in the project rules (`paths.project_rules`). See "Linking commits to the task platform" in the full rules.
8. When a backend change touches the database, add this version's SQL file in the repository's SQL directory following the existing format, use the same SQL for the production change ticket, and record the version number and change in the repository's version registry; the SQL directory, registry and ticket entry are in the release handbook (`paths.release_handbook`). See "Backend database changes" in the full rules.
9. Once a branch is complete and verified (tests pass, independent-review must-fix items cleared), merge it automatically: straight into `main` in repos you control, or into the personal main branch `<prefix>/<username>/master` (default `loome/<username>/master`) and push automatically via `python3 -B <loome>/core/delivery-workflow/delivery.py personal-main sync --repo <path>` in repos whose main is controlled by others. Once all of a worktree's content is merged into main, delete that worktree and its local branch automatically; before deleting it must pass two checks, commit verification and content verification. See "Automatic cleanup of merged worktrees" in the full rules.
10. A large requirement may be split by feature into several child worktrees developed in parallel and merged back into an integration worktree: first decide whether the admission conditions are met; the count is 0 or 2–10 depending on complexity; contracts and hotspot files go first, each child branch is independently reviewed before committing, conflicts are handled by tier, all tests run after each merge, and the whole is reviewed again after everything is merged. See `references/parallel-development.md`.
11. A complex requirement (two or more business repositories, or a plan with 5 or more development tasks) gets a development session plus a progress session: the development session pushes progress summaries at milestones, and the progress session aggregates and shows them, relays the user's answers and records decisions. See "Complex requirements: development session and progress session" in the full rules.
12. Documents never store passwords, tokens, cookies, private keys or real user data.

The project's release branches, environment entry points and task platform come from the project's own documents (`paths.release_handbook`, `paths.project_rules`).

## Verification and scope guardrails

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| `DP-1` | Every defect discovered during manual or browser inspection is turned into an automated regression test case (reproducing the defect and passing with the fix) before closing the task or submitting for merge | Defect found in manual or browser inspection | Must-fix |
| `DP-2` | User-requested task scope is never silently narrowed out of conservatism: the agent executes the full requested scope, or asks the user to clarify/confirm before reducing scope | Every requirement, task or fix | Must-fix |

## Conventions used in this skill and its references

- `<loome>`: the loome install in use: `<repo root>/.loome/` when the repo has a repo-level install (`.loome/install-ledger.json` exists), otherwise `~/.loome/`.
- `<state-root>`: output of `python3 <loome>/install/loome.py state-root`.
- Project config: `.loome/config/project.json` in the project repo, key `paths.<name>` (relative to the repo root unless absolute). Keys used here: `paths.project_rules`, `paths.release_handbook`, `paths.test_hosts` (default `<state-root>/machine/test-hosts.md`), `paths.test_accounts` (default `<state-root>/test-accounts.md`, mode 0600), `paths.data_changes` (no default; ask once).
- "Requirement record": the record the delivery workflow keeps per requirement.
- "The person's username": derived as `paths.project_rules` defines.
