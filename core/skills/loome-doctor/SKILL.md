---
name: loome-doctor
description: Check that the loome install in use is intact (managed files, host pointers, the ignore rule for the local state directory). Use when the loome install may have been changed or be incomplete, or when the pre-commit check fails.
metadata:
  loome-kind: loome
---

# loome-doctor

Verify that the active loome install is intact (managed files, host pointers, and local-state ignore rules). Run each command alone, without pipes or a trailing `echo`: the output ends with its own verdict.

## Rubric

| ID | Check | What passes | When it applies | Level |
| --- | --- | --- | --- | --- |
| `DR-1` | Run against the active install scope | When `.loome/install-ledger.json` exists in the repo, run `python3 .loome/install/loome.py doctor`; otherwise run `python3 ~/.loome/install/loome.py doctor`. Use `python3 <loome>/install/loome.py status` to inspect install, source checkout, health, and clone state together | Every health check | Must |
| `DR-2` | Interpret exit codes and list full findings when needed | Exit `0` means intact; exit `1` lists problems one per line (`doctor --all` shows every item) and prints the repair command on the last line; exit `2` means unable to check (e.g. missing install ledger) | Every `doctor` run | Must |
| `DR-3` | Never edit managed install files in place | Changes go into the loome source repo and are applied via reinstall, never edited directly under the install directory | Whenever repairing or modifying loome | Must |
| `DR-4` | Never install from a git worktree into real `$HOME` | Never run `loome install --repo .` inside a git worktree against the real `$HOME`—it pollutes host configs (such as `~/.codex/config.toml`) and corrupts the worktree's `core.hooksPath`. Always use an isolated temporary `HOME` for worktree tests, and repair the real install only from the primary checkout | Repairing or testing installs from a git worktree | Must |
| `DR-5` | Dogfood onboarding templates in a clean container | Before shipping a colleague or role env template or onboarding guide, run the README end-to-end in a clean container (e.g. Docker) as a non-root user with an empty `$HOME` and verify `doctor` exits `0` | Shipping a colleague/role env template or onboarding guide | Must |
| `DR-6` | Resolve workflow, intake-rule, and callback warnings | Inspect any `workflow (...)` `PROBLEM` or `WARN` lines (missing or invalid `paths.intake_rules`, unset or placeholder `owner`, `delivery.roles.owner` mismatch, missing enabled provider assignee rules, or broken adapter callback hooks) and repair via `loome init --owner <username>` or editing the project config | Whenever `doctor` reports workflow, intake-rule, or adapter warnings/problems | Must |
