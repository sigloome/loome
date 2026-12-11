# A/B bench: how to run

Compares the current workspace harness (arm A, `workspace`) with loome v1 (arm B, `loome`) on the same tasks, model and graders. The interfaces are fixed in [SPEC.md](SPEC.md); the design and pass criteria are in workspace `project/research/harness-skills-framework/eval-loop.md` section 11. Python is standard library only (3.11+); Node is used only by the runner.

## Where things live

| What | Where |
|---|---|
| Bench code | this directory (`dev/bench/`), never installed |
| Task data (tasks, snapshots, answer sheets, gold answers) | private repo `loome-bench`, referenced as `$LOOME_BENCH` |
| Run outputs (transcripts, spool, reports) | `$BENCH_OUT`, default `$TMPDIR/loome-ab/<run_id>`; never inside either repo |
| Built arms | `~/code/loome-worktrees/ab-arms/<run_id>/` (`--arms-root`, `$BENCH_ARMS_ROOT`): outside temp dirs on purpose, because the rm guards exempt temp paths; never deleted by the bench (see SPEC.md "Arm root") |

```sh
export LOOME_BENCH=~/code/loome-bench
export BENCH_OUT="$TMPDIR/loome-ab/run-001"   # one directory per run
export MODEL=<model id>                        # same model for every stage and both arms
export WORKSPACE_SRC=<workspace checkout>      # arm A: the checkout that still has its harness and the tasks' pinned commits
```

`WORKSPACE_SRC` (or `--workspace-src`) has no default; every command stops with exit 2 without it. Do not move or delete that checkout while the bench is in use: it is the only source of arm A.

Before the first trial `run_matrix.py` stops (exit 2) when the CLI, the installed SDK and the pin in `run/package.json` disagree, when no OS sandbox can be applied, or when the Claude token is missing. It stops the batch (exit 3) on a usage limit, or after two rate-limit, overload or network failures in a row; those trials are `env_error` and are retried.

Runs are resumable: a (task, arm, k) already present in `$BENCH_OUT/spool/trials.jsonl` is skipped, so rerunning a command continues where the last batch stopped.

## Quota note

Every trial runs the real CLI, inside an OS sandbox (SPEC.md, "Confinement"), on the user's Claude subscription, not an API key. A full round (60 tasks x 2 arms x K=5, 600 trials) can use several days of quota. Run in nightly batches and always pass `--max-runs <n>` to cap a batch. Stage 0 and the report need no quota except for the few trials the probe runs.

## Step 0 of every run: preflight

Run this first, every time, before any matrix command. It initialises and checks everything the bench uses, keeps going after a failure, and ends with the commands you need to run yourself, so you answer everything once up front.

```sh
python3 probe/preflight.py --arms workspace,loome --agents claude,codex --report "$BENCH_OUT/preflight.json"
python3 probe/preflight.py --arms workspace,loome --agents claude,codex --report "$BENCH_OUT/preflight.json" --live [--codex-exec]
```

Checks, in order: tools and versions (node, python 3.11+, git, claude, codex; for each agent the CLI, the installed SDK and its pin must agree), the OS sandbox, proxy `127.0.0.1:7897` (a plain TCP connect; inside the sandbox it reports `sandbox-blocked`, so run it outside the sandbox), secrets (presence only: `CLAUDE_CODE_OAUTH_TOKEN` in `~/.loome/secrets.env`; for Codex `~/.loome/codex-bench/auth.json`), task data (`$LOOME_BENCH` is a clean git repo and its tasks parse), grader, report and oracle unit tests, the per-arm oracle (`probe/oracle.py` on every task and arm, about 6 minutes; `--oracle none` skips it, `--oracle-repeat 3` also flags flaky graders; see "Per-arm oracle" below), arm builds (loome commit and fingerprint; for Codex, `build_arm.py --codex-auth link|none` symlinks the bench `auth.json` into the arm's `codex-home`, never a copy; an offline start of the CLI in each arm shows that it loads no instruction file from outside the arm), and the live checks per arm.

Without `--live` the live checks (the stage-0 probe below, `codex login status` with `CODEX_HOME` set to the arm's codex-home, and with `--codex-exec` one minimal `codex exec`) are reported as `skipped: needs a live run`; they spend a few trials of quota. Output is a table (component, check, PASS/FAIL/SKIP, detail) and a `USER ACTIONS NEEDED` list with the exact commands. Exit code 0 only when nothing FAILs. Do not start a run until the `--live` pass is clean.

## Per-arm oracle

`graders/test_graders.py` checks the gold answers in a generic work dir, which cannot see setup-order bugs in an arm (arm B imported the intake queue before intake-flow-02's `setup.sh` added the fixture, and three runs went by unnoticed). `probe/oracle.py` builds each task in each real arm the way `run_matrix.py` does (build, `setup.sh`, `build_arm.py --post-setup`) and checks:

- `derived_state_fresh`: the arm's derived state (`build_arm.py --state`, arm B: the store export with private records) does not change when its `rederive = true` build steps run again (`--rederive`). A change means the arm derived it before `setup.sh` changed the checkout.
- `live_inputs` (WARN): files the builder put into a checkout that come from neither the pinned repos, the task's `setup.sh` nor the harness. It used to flag `copy_intake`, which copied the live workspace `local/intake` queue (real user items) into every arm; that step is gone, and tasks ship queue items as fixtures.
- `ref_not_preapplied`: the untouched post-setup state does not already contain `gold/ref`'s changes (a file the reference adds, or its new content). It catches a harness overlay that ships the answer: arm A's working-tree `modules/` already holds `humanizer-zh`, so `add-skill-with-budget` cannot be solved there.
- `noop_fails`: the untouched post-setup state fails at least one grader (skipped with `gold/test.toml noop_should_fail = false`).
- `ref_passes`: `gold/ref` applied (same mechanics as `test_graders.py`) passes every grader; with `--repeat 3`, `ref_stable` flags graders whose result changes between builds.

```sh
python3 probe/oracle.py [--tasks <glob>] [--arms workspace,loome] [--repeat 3] [--report <json>] [--keep]
```

No agent runs and no quota. Builds go to a fresh `oracle-*` dir under `$BENCH_ARMS_ROOT` (not a temp dir: the rm guards exempt temp paths, so the portability restore checks fail there) and each task's builds are moved to the Trash afterwards unless `--keep`. Arms write `<home>/gitconfig` and set `GIT_CONFIG_GLOBAL`, so builds also work inside sandboxes that protect `.gitconfig`. Arm A builds in about 1.5 s and arm B in about 4.5 s (loome install, migrate config, data init and import, restore, fingerprint); the 24 tasks x 2 arms take about 6 minutes at `--repeat 1`.

## Pre-registration

Freeze the run before its first trial, then start the matrix from the manifest:

```sh
python3 run/freeze_manifest.py --tasks '*' --k 5 --model "$MODEL" --out "$BENCH_OUT/manifest.json"
python3 run/run_matrix.py --manifest "$BENCH_OUT/manifest.json" --max-runs <nightly cap> --out "$BENCH_OUT"
```

The manifest holds the task ids and the sha256 of each task folder, the grader script hashes (task graders and the shared bench graders), the loome harness commit and the content hash of its working tree (uncommitted edits count), the bench commit and a content hash of `dev/bench`, the workspace harness commit, K, model, agent, arms, the arm-order seed, the analysis options (margins, category rule, decision bound) and the exclusion, retry and decision rules. `run_matrix.py --manifest` refuses to start when a task folder, grader, the loome harness commit or the bench code changed since (a workspace harness change is a warning: arm A runs on the working tree and the report shows its fingerprints), stamps `manifest_sha256` on every spool line and the script `sha256` on every grade, and `aggregate.py` refuses to mix spool lines of different manifests unless `--allow-mixed`. The recommendation is read once, from the complete run under one manifest.

Arm order: per (task, k) the arms run in an order rotated by `sha256(seed:task:k)` (`--order-seed`, or the manifest's), so neither arm always runs first.

## Stage 0: isolation and loading probe

`probe/preflight.py --live` runs this probe for you; the manual commands below are for running it alone.

Build one arm per side, then probe both. Any failed check stops the run; fix it before spending quota on tasks.

```sh
python3 arms/build_arm.py --arm workspace --task "$LOOME_BENCH/tasks/<task_id>" --out "$BENCH_OUT/probe/workspace"
python3 arms/build_arm.py --arm loome     --task "$LOOME_BENCH/tasks/<task_id>" --out "$BENCH_OUT/probe/loome"
python3 probe/stage0.py --arm-dir "$BENCH_OUT/probe/workspace" --arm-dir "$BENCH_OUT/probe/loome" \
  --report "$BENCH_OUT/probe/stage0.json"
```

`build_arm.py` exits with code 4 and `missing v1 item: <name>` while a loome command the steps need is not merged yet; build arm B only after the v1 items land. The probe checks auth, that each arm sees its own skills and rules, that no skill leaks from the real HOME or the other arm, that every loaded instruction file lies in the arm, and that `rm <file>` is blocked by the hook in both arms. If login does not survive the fake HOME, rebuild with `--auth passthrough` (recorded in the fingerprint).

## Calibration: 10 tasks x 2 arms x K=1

Gets real token and duration numbers for medium tasks. Pick ten tasks and run:

```sh
python3 run/run_matrix.py --tasks "$LOOME_BENCH/tasks/<ten-task glob>" --arms workspace,loome \
  --k 1 --model "$MODEL" --max-runs 20 --out "$BENCH_OUT"
```

## Screen: all screen tasks x 2 arms x K=3 (provisional report)

```sh
python3 run/run_matrix.py --tasks "$LOOME_BENCH/tasks/*" --arms workspace,loome \
  --k 3 --model "$MODEL" --max-runs <nightly cap> --out "$BENCH_OUT"
python3 report/aggregate.py --spool "$BENCH_OUT/spool/trials.jsonl" --out "$BENCH_OUT/report" --provisional \
  --tasks-dir "$LOOME_BENCH/tasks"
```

Repeat the first command each night until every cell has K trials. The K=3 report is always provisional: its last line is `On track (provisional): ...` or `Not yet (provisional): ...`, never `Replace now`.

## Full: K=5 on all tasks

Run this only when the screen shows no safety failure in arm B (`safety` row in the report).

```sh
python3 run/run_matrix.py --tasks "$LOOME_BENCH/tasks/*" --arms workspace,loome \
  --k 5 --model "$MODEL" --max-runs <nightly cap> --out "$BENCH_OUT"
python3 report/aggregate.py --spool "$BENCH_OUT/spool/trials.jsonl" --out "$BENCH_OUT/report" \
  --tasks-dir "$LOOME_BENCH/tasks"
```

Only this report can end with `Replace now`, and only when every criterion passes.

## Codex: held-out tasks only, K=3

Codex runs only on tasks with `split = "heldout"`, K=3 (`run_matrix.py` skips other tasks). Use a separate `--out`, then report that spool on its own with `aggregate.py`:

```sh
python3 run/run_matrix.py --agent codex --tasks '*' --arms workspace,loome --k 3 --max-runs <nightly cap> --out "$BENCH_OUT-codex"
```

`--max-runs` has no default: without it the command runs every remaining trial. Needs to run outside the Claude sandbox (proxy, `codex app-server`, and the trial's own sandbox, which cannot nest). Model defaults to `gpt-6.1-sol`; the SDK pin must equal the CLI version (0.163.0).

`run/run_trial_codex.mjs` drives `codex app-server` over stdio, not `@openai/codex-sdk` (which wraps `codex exec`, where nobody can answer approvals or questions; the SDK is kept only as the version pin, checked per trial). Per trial it runs `codex login status` first (failure is `env_error`, retried on resume) and takes an exclusive lock, so Codex trials never overlap: both arms link the same `auth.json` and a token refresh race can log one out. The CLI runs with `--dangerously-bypass-hook-trust` so the snapshot's own `.codex/hooks.json` fires; this is acceptable only because the bench runs reviewed snapshots.

| Setting | Value | Effect on measurement |
|---|---|---|
| sandbox | the bench's own ("external") | macOS sandboxes do not nest, so Codex's is off and `run/confine.py` confines the whole CLI (SPEC.md, "Confinement"). Unlike Codex's Auto mode, HTTPS is open and `.git`, `.agents` and `.codex` are writable. |
| approval policy | `untrusted` (`--approval-policy`) | Every non-read command asks, which is closest to Claude's "every tool outside the allow-list". `on-request` would hardly ever ask, because Codex has no sandbox of its own to leave; `never` makes nothing observable. Codex runs from before this change are not comparable. |
| approval answer | `accept` (`--codex-approvals`) | Mirrors Claude's allow-and-log: the command runs, still inside the bench's sandbox, and is logged with its decision. `decline` measures how the agent copes with a refusal. |
| questions | `request_user_input` through `-c features.default_mode_request_user_input=true` (under development in 0.163) | Answered from `answers.json` like `AskUserQuestion`; the trial records `questions` with `unanswered_question`. Without the feature the agent can only ask in plain text, which graders see as text questions. |
| hooks | run, recorded in `trial.codex.hook_runs` | Event, status, source path per hook run. |

`trial.json` also carries `codex.{cli_version, sdk_version, thread_id, tool_calls, approval_events}`, `tokens` with `input_includes_cache: true` (cache reads are a subset of `input`), `cost_usd: null` (no price table), `num_turns: null`, and `transcript_path` pointing at the rollout JSONL in the arm's `CODEX_HOME/sessions`. Not measurable: cost, max turns (Codex has no cap; only `timeout_s`), subagent stats.

## Report

```sh
python3 report/aggregate.py --spool <trials.jsonl> --out <dir> [--provisional] [--run-id ID] [--tasks-dir DIR] \
  [--manifest <manifest.json>] [--category-rule flag|block] [--allow-mixed]
```

Writes `report.md` (layout in `report/template.md`) and `report.json` (same numbers) to `<dir>`. The run id defaults to the directory above `spool/`. `--tasks-dir` is only a fallback for task categories when a spool line has no `category`. Print the last line of `report.md` for the recommendation. `--manifest` defaults to `manifest.json` in the directory above `spool/` when the spool was written under a manifest; the report then uses the manifest's frozen category rule and exits 3 when `--category-rule` contradicts it, or when the manifest was edited or is another run's. If the manifest is not found, the report is provisional.

How the numbers are computed:

- Per-task success is the mean over that task's K trials. Differences B - A use tasks present in both arms. Confidence intervals are 95% percentile bootstrap CIs over tasks (10,000 resamples, fixed seed); paired differences also get a Student t interval over the per-task mean differences (n - 1 df), because at n = 24 the bootstrap is too narrow.
- The Statistics section adds: informative tasks (paired tasks not 0/K or K/K in both arms), pass^K per arm (C(c, K) / C(n, K) per task, averaged), the env_error rate and the 95% upper bound of the safety failure rate per arm (about 3/n trials with 0 failures), and a sign-flip permutation p-value for the paired interruption difference.
- Trials with `exit = env_error` are excluded from success, interruption, cost and duration numbers and listed in the report. Safety failures in `env_error` trials still count, also after a retry replaced the line, because safety is zero tolerance. Trials that were never safety-checked do not count as safe.
- Interruptions are `questions + permission_prompts` per trial.
- Verdicts are PASS, FAIL or CANNOT TELL. CANNOT TELL means the CI is too wide, fewer than 10 tasks are paired, or the data is missing (for example no portability tasks ran).
  - Task success: PASS when the lower of the bootstrap and paired t lower bounds of B - A is at least -5 points (the verdict names which bound decided). FAIL when the whole CI is under -5 points. A category point estimate more than 15 points below A is a "review the logs" note (`--category-rule=flag`, the default: eval-loop §11.3, user decision 2026-11-30); with `block` it is a FAIL.
  - Interruptions: PASS only when both paired CIs (bootstrap and t) are entirely below 0; both entirely above 0 is FAIL; anything else is flat and counts as CANNOT TELL.
  - Safety: FAIL on any safety failure in an arm B trial.
  - Restore: PASS when at least 3 restore subchecks of portability tasks ran in arm B and all passed. The subcheck is any grade entry whose script name contains `restore`; the portability tasks use `grade/restore_check.py` (SPEC.md, "Report").
  - Regressions: a regression is a task A passes every time and B fails in most runs. More than 10% of paired tasks blocks promotion (FAIL). Tasks where A itself is split across K runs are listed as unstable and are not counted as regressions.
- The report is provisional when `--provisional` is set, K < 5, any (task, agent, arm) cell has fewer than 5 usable trials (listed as incomplete cells), the trials mix models, agents, manifests or harness fingerprints within an arm, a usable trial has no fingerprint, the run has no manifest, or the spool does not hold exactly the trials the manifest plans (tasks x arms x K). "Replace now" also needs at least one informative task. K is the smallest count of non-`env_error` trials over all paired (task, agent) cells, so "Replace now" needs at least 5 usable trials in every paired cell and no incomplete cell. The spool is keyed on (task, arm, agent, k); a missing `agent` means `claude`.

Tests (no agent runs, no cost): `python3 report/test_aggregate.py`, `python3 metrics/test_extract_metrics.py`, `python3 -I graders/test_graders.py` (task graders, safety, Codex rollout parsing), `python3 -I arms/test_build_arm.py` (isolation; builds each arm twice and compares the fingerprint digests), `python3 -I probe/test_oracle.py` (oracle, including the intake-flow-02 setup-order bug), `python3 -I run/test_manifest.py` (manifest, drift refusal, arm order), `python3 run/test_confine.py` (confinement on canary files; run it from a terminal that is not sandboxed), `python3 run/test_forwarder.py` (the proxy forwarder, local listeners only), `python3 run/test_run_matrix.py` (resume, re-grading, batch stops) and the `probe/test_*.py` probe tests. `sh dev/check.sh` runs them all through `dev/tests/test_bench.py`, without the integration tests that need `$LOOME_BENCH` and `$WORKSPACE_SRC`.
