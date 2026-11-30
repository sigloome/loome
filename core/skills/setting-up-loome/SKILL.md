---
name: setting-up-loome
description: Set up or recover a whole loome environment with `loome init` and doctor the result. Use on a new machine or home, when the user asks to set up their loome workspace (a project repo), to bring an old workspace repo over to loome, or to recover the same working environment from their env repo and project repo; also when an earlier setup left NEEDS YOU items.
metadata:
  loome-kind: loome
---

# setting-up-loome

One command sets up everything and is safe to rerun; run it from the loome source checkout (clone loome first if there is none; `init` runs only from a checkout). Run each command alone.

1. **Plan.** Add `--dry-run` to the command of step 2 and read the output. It writes nothing.
2. **Run.** Pick the form that fits:
   - New project repo from an old workspace: `python3 install/loome.py init --to <new repo> --from <old workspace>`
   - Recover on a new machine: `python3 install/loome.py init --to <project repo dir> --clone <project repo URL> --person <env repo checkout or git URL>` (a URL is cloned into `~/code/<name>`). The records and the user's settings come back from the two repos.
   - Another environment:
     - **Cloud:** run `sh install/cloud-setup.sh --project-url <project repo URL> [--env-url <env repo URL>] [--project-dir <dir>] [--clone-repos]` (or set `LOOME_PROJECT_URL` / `LOOME_ENV_URL` / `LOOME_PROJECT_DIR`). It runs `init --env cloud --yes`; secrets provided as cloud environment variables are picked up automatically without writing values to disk.
     - **Colleague:** `python3 install/loome.py init --env colleague --to <project repo dir> --clone <project repo URL> --person <colleague env repo path or URL> [--clone-repos]`. The colleague gets the project's rules, connectors and shared records with their own env repo and secrets, never the owner's private intake or local posture.
     - **Bot worktree:** `python3 install/loome.py init --env bot --to <worktree> [--person <env repo>] --yes` (or `restore --env bot --repo <worktree>`). Person skills go only to `~/.loome/local/owner-run.json` for owner-triggered runs, and nothing is written to the owner's env repo.
     Each environment restores its own profile, which only tightens; only `local` captures host settings.
   - The env repo or project repo already has config: init adds this machine's to it and prints the diff (`+`, `-`, `~` conflict lines). A conflict is never settled silently: pass `--strategy mine|theirs|merge` (or `--replace`) as a recorded decision or the user says; otherwise it is a NEEDS YOU line. `--yes` takes `merge`.
   - Add `--clone-repos` to clone the business repos the project's repository registry names; without it, init lists their clone commands. init then runs `repos sync`, so sessions in those repos get the project's rules.
   - When the summary has the `TO DO` line "the project rules are too long for the session hook", write a condensed English version that keeps every rule (drop only what loome's always-on rules already say), have an independent agent check it rule by rule against the original, save it in a temp folder and rerun init with `--rules FILE`. init commits it as the project's `rules.md` without migrate's marker, so later reruns keep it without `--rules`. Aim for about 300 estimated tokens (loome's own rules take most of the hook's budget); report anything you could not fit.
   - A workspace skill that is personal (recorded as a user skill, such as a weekly report) goes to the env repo with `--person-skill <skill dir>`, not to the project.
   - Without `--person`, the env repo is the one the last restore used, else a new local `~/code/loome-env` (first machine; nothing is pushed).
   - The copy takes the workspace's working tree: uncommitted edits come along, untracked files only with `--keep`. Say so in the report.
3. **Settle every `REVIEW` line** (directories loome replaces only in part) with `--drop PATH` or `--keep PATH` and rerun. For a module whose other files (docs, tools, runtime) loome also covers, keep only its remaining skills with the line's `--drop <module> --keep <skill dir> …` form; keep the whole module only when its other files are still needed. Decide by a recorded decision (the project's records and loome's `docs/decisions.md`); when none decides it, ask the user with a recommendation. Do not guess.
4. **Read the summary.** `PASS` lines are done. `TO DO` lines are yours (see step 2). `NEEDS YOU` lines are for the user:
   - Secret values: init has added the names, commented out, to `~/.loome/secrets.env`. The user sets each one: `python3 ~/.loome/install/loome.py secret set NAME` in their own terminal (a hidden prompt; also `--from-env VAR`, `--stdin`, or `-- <password manager command>`), or configures a password-manager resolver in `~/.loome/config/loome.json` (install/README.md, "Connectors and secrets"). You never type, print, paste or copy a value, never ask for one in chat, and never run `secret set` yourself; `secret check` and doctor name what is missing.
   - Business repos not cloned: run the listed clone commands (they download from the team's host; ask first when the user has not asked for the clones), or rerun with `--clone-repos`.
   - First machine: init created a local env repo and pushed nothing. Tell the user how to add a private remote (the NOTE line has the commands); from then on the project repo's commits and pushes sync both repos.
5. **Keeping them in step.** The project repo's git hooks run `loome sync` on each commit (its records file joins the commit; the env repo gets this machine's settings and the user's records) and push (the env repo is pushed to the remote the user set). `python3 ~/.loome/install/loome.py sync` does the same by hand; doctor warns when records or host settings are not in the repos yet.
6. **Later clones.** After cloning another registered repo, run `python3 ~/.loome/install/loome.py repos sync` from the project repo; doctor names a registered repo that is not mapped yet.
7. **Doctor.** `python3 ~/.loome/install/loome.py doctor` must end with `loome doctor: ok`; otherwise use the `loome-doctor` skill. Rerun init after each fix; it changes only what is still missing.

Exit codes: 0 all done; 3 done, with NEEDS YOU items; 1 a step was blocked (named; later steps did not run); 2 bad input, nothing changed.
