---
name: setting-up-loome
description: Set up or recover a whole loome environment with `loome init` and doctor the result. Use on a new machine or home, when the user asks to set up their loome workspace (a project repo), to bring an old workspace repo over to loome, or to recover the same working environment from their env repo and project repo; also when an earlier setup left NEEDS YOU items.
metadata:
  loome-kind: loome
---

# setting-up-loome

One rerun-safe command sets up or recovers a loome environment from a loome source checkout (`python3 install/loome.py init ...`). Run each loome command alone (no `cd`, `;`, pipes, or trailing `echo $?`).

## Rubric

| ID | Check | What passes | When it applies | Level |
| --- | --- | --- | --- | --- |
| `SU-1` | Dry-run plan first | Run the planned `init` command with `--dry-run` before writing, read its plan and `REVIEW` / `DISCOVERED` output, and confirm the target directories | Every setup or recovery run | Must |
| `SU-2` | Match the command form to the scenario | Workspace migration uses `--to <new repo> --from <old workspace>`; new-machine recovery uses `--to <dir> --clone <project URL> --person <env dir or URL>`; Cloud uses `sh install/cloud-setup.sh --project-url <url> [--env-url <url>]` (`init --env cloud --yes`); Colleague uses `--env colleague --to <dir> --clone <url> --person <colleague env>`; Bot worktree uses `--env bot --to <worktree> [--person <env>] --yes` | Every `init` invocation | Must |
| `SU-3` | Keep flags simple via answers or interactive defaults | At a terminal, let the user accept recommended defaults on Enter; without a terminal, use `--answers FILE` (JSON), committed `.loome/config/init-answers.json`, or `--yes` for defaults. Remember that clone-local `<git dir>/loome/init-answers.json` replays choices on reruns and anything can be changed later | When settling `REVIEW` items or rerunning `init` | Must |
| `SU-4` | Settle conflicts and `REVIEW` items without guessing | Config conflicts (`~` lines) are settled only by `--strategy mine\|theirs\|merge` / `--replace` as a recorded decision or the user directs (or interactively at a terminal); `REVIEW` items use recorded decisions, `--answers`, or user confirmation | Whenever `init` reports conflicts or `REVIEW` lines | Must |
| `SU-5` | Optional repo discovery (`--scan`) | When asked to detect existing repos, pass `--scan DIR` (repeatable). Interactively let the user pick; non-interactively review `DISCOVERED` lines with the user or recorded decisions, then rerun with `--register-repo NAME` or `--yes` so repos are registered, synced (`repos sync`), and restored | When scanning folders for existing git repos | Should |
| `SU-6` | Business repo clones remain opt-in | Pass `--clone-repos` only when the user asked to clone missing repos; otherwise report the listed clone commands. Report when uncommitted workspace edits came along (`--from` copies working-tree content; untracked files only with `--keep`) | When the registry names uncloned repos or `--from` is used | Must |
| `SU-7` | Condense oversized project rules | If summary has `TO DO` "project rules are too long for the session hook", write a condensed English version (~300 estimated tokens) keeping every rule, have an independent reviewer verify it rule by rule, save to a temp file, and rerun with `--rules FILE` | When summary contains the oversized-rules `TO DO` | Must |
| `SU-8` | Keep secrets out of agent context | Never ask for, type, print, paste, or copy secret values, and never run `loome secret set`; hand missing secret names to the user (`python3 ~/.loome/install/loome.py secret set NAME` or a password-manager resolver in `~/.loome/config/loome.json`) | Whenever `NEEDS YOU` lists missing secrets | Must |
| `SU-9` | Surface all remaining `NEEDS YOU` and `NOTE` items | Report missing secrets, uncloned repos, untrusted business repos (open once in host and accept trust dialog), missing hook executables, missing host CLIs on `PATH`, and first-machine private remote commands | Every completed `init` run | Must |
| `SU-10` | Finish with healthy `doctor` | `python3 ~/.loome/install/loome.py doctor` ends with `loome doctor: ok` (exit 0); if not, follow the `loome-doctor` skill and rerun `init` | End of every setup or recovery | Must |
| `SU-11` | Never install from a worktree into real `$HOME` | Never run `loome install --repo .` (or `loome install`) inside a git worktree against the real `$HOME`—it pollutes host configs (such as `~/.codex/config.toml`) and corrupts the worktree's `core.hooksPath`; always pass an isolated temporary `HOME` (and host config dir overrides) when testing installs from a worktree | Testing or installing from a git worktree | Must |
| `SU-12` | Clean-container dogfooding for onboarding templates | Before shipping a colleague or role env template or onboarding guide, test its README end-to-end in a clean container (e.g. Docker) as a non-root user with an empty `$HOME` | Shipping a colleague/role env template or onboarding guide | Must |
| `SU-13` | Propose one complete default workflow config at init | Run `init --dry-run [--owner <username>]` first and present the full proposed workflow defaults in one turn (owner identity, `delivery.roles.owner`, `.loome/config/intake-rules.json` with `owner-bug`, `owner-any`, and discovered adapter default rules from `adapters/*/intake/channel.json` such as provider-assigned items with `auto_start: false`, `intake_processor.push`, and `callbacks.defaults`) so the user can approve or adjust in one reply; rerun with `--owner` / `--answers` and verify with `doctor` | Every fresh project setup or whenever `project.json` / `intake-rules.json` defaults are missing | Must |

## Reference notes

- **Person skills:** a personal skill from an old workspace (such as a weekly report) moves to the env repo via `--person-skill <skill dir>`, not the project repo.
- **Scheduled triggers (print-only):** `--reconcile-trigger` (when feedback pipeline stages are active) and `--test-trigger` (when any repo in `delivery.tests` sets `full_suite: "scheduled"`) accept `agent-cron|launchd|cron|manual` via CLI flags or `--answers`, default to `agent-cron`, print setup notes only, and never install OS schedules automatically. Reconfigure test triggers later with `delivery.py test trigger --repo <repo> --mode <mode>`.
- **Staying in sync:** restore installs `pre-commit` and `pre-push` sync hooks in the project repo; `python3 ~/.loome/install/loome.py sync` runs the same sync by hand. After cloning a newly registered repo later, run `python3 ~/.loome/install/loome.py repos sync`.
- **Exit codes:** `0` done; `3` done with `NEEDS YOU` items; `1` blocked (later steps skipped); `2` bad input (nothing changed).
