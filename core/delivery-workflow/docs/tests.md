# Tests as the definition of done

A feature is ready, and a bug is fixed, exactly when the tests that encode it pass. This applies to every `work_item` (epic, feature, bug, improvement, chore or task), in every repo the project builds, and to loome itself (its config is `dev/loome-project.json`: `delivery.py --config dev/loome-project.json test … --repo loome`).

Basis: decisions.md, "2026-11-28 (tests as the definition of done for project work)" (the user's request) and "… the user's answers". The survey is kept in the workspace that asked for it.

- **Enforcement.** The agent follows the flow below, and independent reviewers apply both [test-rubric.md](test-rubric.md) (`TD-1`..`TD-12`, process and run evidence) and [test-coverage-rubric.md](test-coverage-rubric.md) (`TC-1`..`TC-4` and `TA-1`..`TA-12`, chain fidelity, mock discipline and authoring completeness). This keeps Superpowers-style flow + rubric enforcement without tightening stage gates; `delivery.py test status` gives the mechanical part of `TD` to cite.
- **Timing.** Include [SP-1..5](speed-rubric.md) in the plan, item and diff runs, integration, acceptance, release checks and feedback regressions. Retain per-page and per-operation proof beside run IDs. Functional success alone cannot close an applicable item. The interactive coordinator follows [IS-1..4](../../rules/delegation.md) for long runs and every test-found repair.
- **Bugs.** A bug uses the same flow, plus its red run at the exposed seam (`TC-3`, [bug-workflow.md](bug-workflow.md)).

## The flow

The `development-workflow` skill carries this graph too, since that is what the agent reads while working ([SKILL.md](../../skills/development-workflow/SKILL.md)).

```mermaid
flowchart TD
  A[Plan: one test per acceptance criterion, named alias.ACn] --> B[Write the test first]
  B --> C{Bug?}
  C -- yes --> D[test run --item --expect fail]
  D --> E{Fails on its assertion?}
  E -- "no: errors, or passes" --> B
  E -- yes --> F[Implement or fix]
  C -- no --> F
  F --> G[test run --item]
  G --> H{Passed, total > 0?}
  H -- no --> F
  H -- yes --> S{Page and API speed verified or justified N/A?}
  S -- no --> F
  S -- yes --> I[test run --diff base]
  I --> J{Passed, unmapped handled?}
  J -- no --> F
  J -- yes --> K[test status: done true]
  K --> L[Review applies the rubric]
  L --> M{Merge into a main branch?}
  M -- yes --> N[test policy --trigger merge; full run when required]
  N --> O{Passed, or only baseline failures?}
  O -- no --> F
  O -- yes --> P[Merge]
  P --> Q[Release verification: acceptance runs on the test environment, test record --trigger release]
```

**Never claim "done", "fixed" or "ready" without a passing run recorded in this session for the commit you are claiming.** A run on uncommitted changes counts for development only; rerun after committing.

## Where it is checked

| Point | What runs | Who checks | Phase it belongs to ([stages.md](stages.md)) |
| --- | --- | --- | --- |
| Plan | each acceptance criterion gets a planned test ID in the coverage table; criteria that can't be automated are marked `agent` (browser, device, screenshot; evidence recorded) with how they will be verified, or `manual` only when an agent cannot, with the reason | the agent; the plan confirmation | `planned` |
| Development | the item's tests (`--item`), and the bug's red run first | the agent, every change | `implementing` |
| Before commit and review | the change's tests (`--diff <base>`) | the agent; the reviewer checks the runs | `verified` |
| Before merge into a main branch | the full suite when the repo's policy says so | the agent; the merge report names the run | `mr_ready` → `merged` |
| After merging parallel sub-branches | the full suite of the integration branch, under the same policy | the main agent | integration |
| Release verification | acceptance tests (E2E or manual) on the test environment, recorded with `--env` | the agent; the person accepting | `test_deployed` → `accepted` |

The `tests` gate evidence (and a bug's `regression_test`) must list the run aliases (`"runs": ["TR-…"]`), and the gate accepts only a `test run` record that passed with executed tests on a clean tree at the branch's current commit ([stages.md](stages.md#test-runs-the-tests-and-regression_test-gates)). A repo with no test command, or tests that run only elsewhere, uses the named `exception` described there.

## Naming tests after work items

A test names the item it proves **in the test itself**: the item's alias in the test's name, tag or marker. The alias is only that token: reports name the item by the user's number, which `test select` and `test status` list beside each alias in `item_names`.
- `[WI-1a2b3c4d]` names a work item (epic, feature, bug, chore or task).
- `[WI-1a2b3c4d.AC2]` names acceptance criterion AC2 of that item.

Aliases are matched case-insensitively and need no brackets: `@Tag("WI-1a2b3c4d")` counts too.

- **Scanning.** loome finds an item's tests by scanning the repo's test files for its alias and its direct children's aliases. So the link survives moves, renames and a rebuilt store.
- **Selection is file-level.** A selected file runs whole, so keep one item's tests together in their own file or class where the framework allows. Stack recipes are in `adapters/test-runners/README.md`.
- **Criteria.** An item's acceptance criteria are its `acceptance` list, in order: `AC1`, `AC2`, … (an entry may also be `{"id": "AC3", "text": …}`). With one criterion, the plain alias is enough.
- **Durable features.** Tests outlive iterations, and the alias stays as the trace from test to requirement. A later change to the same feature adds its own item's alias next to the old one; it doesn't replace it.

Tests live where the repo already keeps them, in its own framework and style (the development process, "Follow the target repository's specs and tests"). loome adds no directory layout of its own. E2E tests follow the repo's E2E layout, or `e2e/` when there is none.

## Selecting tests

`delivery.py test select` writes nothing and prints the files, why each was picked, and the command.

| Mode | Picks |
| --- | --- |
| `--item <ref>` | test files naming the work item or any of its direct children |
| `--diff <base>` | changes since the merge base with `<base>`, plus uncommitted and untracked files. Applies `SEL-1`, `SEL-2`, `SEL-4`..`SEL-8`, `SEL-11`, `SEL-12` (`SEL-3` transitive dependents and `SEL-10` escape comparison remain build-tool/full-run follow-ups): `full_triggers` escalate to the full suite (`SEL-1`); union of changed test files, `map`-derived tests and open-item/decision/check `scopes` (`SEL-2`), last diff-run failures (`SEL-4`), `@smoke`/`[smoke]` tests (`SEL-5`), and `risk:<tag>` tests matching changed paths' `risk` tags (`SEL-6`). Quarantined files are excluded and always listed in `quarantined` (`SEL-8`). Each selected file records `sel_reasons`, and unselected risk-tagged tests are counted in `risk_omitted` (`SEL-11`). Files nothing covers are listed in `unmapped` (`SEL-7`). |
| `--full` | the repo's full-suite command |

An empty selection is an error (`empty_selection`), never a pass (`SEL-12`). With `--item` it means the tests aren't written yet. With `--diff`, if only `smoke` or `last_failures` matched while `unmapped` sources exist (zero direct `SEL-2` or `SEL-6` matches), `select` still fails with `empty_selection` so smoke tests never mask missing coverage. Cover each `unmapped` file with a test, a `map` rule or an item `scopes` entry, or run the full suite and say why.

## The full suite

Each repo sets `full_suite` in its test config:

| Value | Meaning |
| --- | --- |
| `on_merge` (default) | run the full suite before any merge into a main branch (the repo's main or a personal main), and after merging parallel sub-branches |
| `batched` | run diff-scoped tests on merge (unless measured full-suite duration is below `small_suite_threshold_s` or `escalate_on_merge` is true) and batch full-suite runs using adaptive or pinned timings (`drain`, `max_wait`, `schedule`), storing state in `<state-root>/test-suite-state/<safe-repo-id>.json` |
| `manual` | only when someone asks |
| `scheduled` | on `schedule` (e.g. `daily`, `weekly`, or a 5-field cron expression), configured via `loome init --test-trigger` or `delivery.py test trigger --repo <r> [--mode agent-cron\|launchd\|cron\|manual] [--repo-dir <path>]` (print-only) |
| `never` | never; the reason belongs in the project's notes |

`delivery.py test policy --repo <r> --trigger merge` answers whether a full run is required. When the full suite already fails on the base commit, record a full run there too. That run's failures are the baseline: list them in the merge report, and they don't block. Any new failure blocks. The records keep counts and a short tail, so compare the failing test names in the two runs' full logs (`log`).

### Scheduled full-suite trigger (print only — never install automatically)

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| TT-1 | Trigger setup is offered only when a repo sets `full_suite: "scheduled"` or when the user asks to configure or change it (silent otherwise) | Init / trigger setup | Must-fix |
| TT-2 | `agent-cron` (host scheduled task running `commands.full` and recording any failure or newly skipped test with `delivery.py work-item add`) is recommended as the default; `launchd`, `cron`, and `manual` are optional alternatives | Init / trigger setup | Suggestion |
| TT-3 | Output is strictly print-only; neither `loome init --test-trigger` nor `delivery.py test trigger` installs OS plists, crontab entries, or host schedules automatically | Init / trigger setup | Must-fix |

- **During setup:** `loome init` checks `.loome/config/project.json` for repos with `full_suite: "scheduled"`, defaults to `agent-cron` (override with `--test-trigger agent-cron|launchd|cron|manual` or `test_trigger` in `--answers`), saves the choice clone-locally, and prints a concise setup note.
- **Manual reconfiguration:** run `python3 -B <loome>/core/delivery-workflow/delivery.py test trigger --repo <r> [--mode agent-cron|launchd|cron|manual] [--repo-dir <path>]` to print the structured prompt, `launchd` XML plist + `launchctl` command, `crontab` entry, or on-demand instructions.

## Recording runs

`delivery.py test run` selects, runs the command in the checkout, and records a `testrun` record (alias `TR-…`) linked `verifies` to each item.

The record holds:
- repo, mode, items, base, files, command;
- exit code, counts (from the repo's `count` pattern), outcome (`passed`, `failed`, `no_tests`, `error`) and `expect` (`pass`, or `fail` for a red run);
- `source: "run"` (`test record` writes `recorded`), the checkout `root` and `branch`, commit and dirty flag, `started_at`, `ended_at` and duration, the last 30 lines of output, the full log under `<requirements workdir>/test-runs/`. The record holds no environment variables;
- `trigger`, `by`, and `transcript` (the session or transcript reference).

A run passes only with exit code 0 and at least one non-skipped test. A run whose count can't be read is `no_tests`, which doesn't pass. A non-zero exit is `failed` when the count shows failing tests (or, with no failure count, any counted tests). It is `error` when no test failure was counted, such as a crash before the tests, a timeout, or only errored tests. A red run (`--expect fail`) meets its expectation only as `failed`, and, when the count has a failure figure, only with failures. `test record` stores a `passed` run with no counted tests as `no_tests`.

`test run` exits 0 whenever the run was recorded, including when the tests failed. Read `outcome` and `met_expectation` in the envelope; a missed expectation also adds a warning.

`delivery.py test record` records a run made elsewhere: CI, an E2E suite on the test environment, or a manual check. Pass `--env` and `--log` (a path or URL), and `--root` when the checkout holding `--commit` is not the current one. Its record says `source: "recorded"`: the program did not run it, so the `tests` gate takes it only under the `remote_only` exception.

`delivery.py test status <item> --repo <r>` reports:
- the item's test files;
- each acceptance criterion and whether a test names it;
- the runs, and red-then-green for bugs;
- `missing` and `done`. `done` means TD-1, TD-2 (found by scanning), TD-5 and TD-6 hold mechanically: every criterion has a named test, and the latest item or full run passed on a clean, named commit that is HEAD (a `test record` without `--commit` can't make an item done). For bugs, a red run was followed by a green one. Without `--repo` the tests aren't scanned, so `done` stays false. TD-3, TD-4's cause of failure, TD-7 and the rest are for the agent and the reviewer to judge.

## Project config

`delivery.tests.<logical repo>` in `.loome/config/project.json`:

| Key | Meaning |
| --- | --- |
| `files` | globs of test files (`**/` any directories, `*` within one) |
| `commands.files` | command template for selected files: `{files}` shell-quoted paths, `{names}` comma-joined file names without extension |
| `commands.full` | the full-suite command |
| `count` | regex with named groups `total`, `passed`, `failed`, `errors`, `skipped`; the last match counts |
| `map` | `[{"from": <regex on a changed path>, "to": <test path, \1 for groups>}]` |
| `full_triggers` | globs whose change means the full suite: build files, lockfiles, test config |
| `ignore` | globs never counted as unmapped, e.g. docs |
| `risk` | `[{"glob": <path glob>, "tags": ["authz", "money", …]}]` — touching a matched path pulls in every test carrying `risk:<tag>` (`SEL-6`) |
| `quarantine` | globs of quarantined test files excluded from selection and listed in every run (`SEL-8`) |
| `full_suite`, `schedule` | the full-suite policy above |
| `batched` | optional object for `full_suite: "batched"`: `small_suite_threshold_s` (60s), `quiet_window_s` (`"auto"` or seconds), `max_wait_s` (`"auto"` or seconds), `schedule` (`"daily"`), `adaptive` (true), `min_quiet_window_s`/`max_quiet_window_s`, `min_max_wait_s`/`max_max_wait_s`, `base_full_timeout_s`, `escalate_on_merge` (false). Adaptive timings scale from the rolling median of observed full-suite durations and trigger on `drain` (0 active runs + quiet window), `max_wait`, or `schedule`. |

Test files opt into `SEL-5` and `SEL-6` via explicit markers in file text: `@smoke`, `[smoke]`, `@Tag("smoke")`, `@pytest.mark.smoke`, or `loome: smoke` for smoke tests; `risk:<tag>` (e.g. `[risk:authz]`, `@Tag("risk:money")`) for risk-tagged suites.

Commands run in the checkout given by `--root` (default: the current git top level). Recipes for common runners are in `adapters/test-runners/README.md`.

## Mirroring to a task platform

The test code is the source of truth. A project whose platform keeps test cases (its requirements adapter) may mirror acceptance-level cases and one result per release, after the user confirms the write. Unit-test runs are not mirrored. The platform IDs go on the loome record as external links.
