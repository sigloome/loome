# Tests as the definition of done

A feature is ready, and a bug is fixed, exactly when the tests that encode it pass. This applies to every work item (iteration or task) and every bug, in every repo the project builds, and to loome itself (its config is `dev/loome-project.json`: `delivery.py --config dev/loome-project.json test … --repo loome`).

Basis: decisions.md, "2026-11-28 (tests as the definition of done for project work)" (the user's request) and "… the user's answers". The survey is kept in the workspace that asked for it.

- **Enforcement.** The agent follows the flow below, and the reviewer applies the [rubric](test-rubric.md). This is the way Superpowers' TDD skill works: a drawn flow and natural-language rules. No stage gate is changed for it. `delivery.py test status` gives the mechanical part of the rubric to cite.
- **Bugs.** A bug uses the same flow, plus its red run ([bug-workflow.md](bug-workflow.md)).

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
  H -- yes --> I[test run --diff base]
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
| Plan | each acceptance criterion gets a planned test ID in the coverage table; criteria that can't be automated are marked `manual` with how they will be verified | the agent; the plan confirmation | `planned` |
| Development | the item's tests (`--item`), and the bug's red run first | the agent, every change | `implementing` |
| Before commit and review | the change's tests (`--diff <base>`) | the agent; the reviewer checks the runs | `verified` |
| Before merge into a main branch | the full suite when the repo's policy says so | the agent; the merge report names the run | `mr_ready` → `merged` |
| After merging parallel sub-branches | the full suite of the integration branch, under the same policy | the main agent | integration |
| Release verification | acceptance tests (E2E or manual) on the test environment, recorded with `--env` | the agent; the person accepting | `test_deployed` → `accepted` |

The `tests` gate evidence keeps its current check (`test_count > 0`). Also list the run aliases there (`"runs": ["TR-…"]`), so the evidence points at records instead of retyped numbers.

## Naming tests after work items

A test names the item it proves **in the test itself**: the item's alias in the test's name, tag or marker. The alias is only that token: reports name the item by the user's number, which `test select` and `test status` list beside each alias in `item_names`.
- `[T-1a2b3c4d]` names a task, and `[IT-1a2b3c4d]` an iteration or bug.
- `[IT-1a2b3c4d.AC2]` names acceptance criterion AC2 of that item.

Aliases are matched case-insensitively and need no brackets: `@Tag("T-1a2b3c4d")` counts too.

- **Scanning.** loome finds an item's tests by scanning the repo's test files for its alias and its tasks' aliases. So the link survives moves, renames and a rebuilt store.
- **Selection is file-level.** A selected file runs whole, so keep one item's tests together in their own file or class where the framework allows. Stack recipes are in `adapters/test-runners/README.md`.
- **Criteria.** An item's acceptance criteria are its `acceptance` list, in order: `AC1`, `AC2`, … (an entry may also be `{"id": "AC3", "text": …}`). With one criterion, the plain alias is enough.
- **Durable features.** Tests outlive iterations, and the alias stays as the trace from test to requirement. A later change to the same feature adds its own item's alias next to the old one; it doesn't replace it.

Tests live where the repo already keeps them, in its own framework and style (the development process, "Follow the target repository's specs and tests"). loome adds no directory layout of its own. E2E tests follow the repo's E2E layout, or `e2e/` when there is none.

## Selecting tests

`delivery.py test select` writes nothing and prints the files, why each was picked, and the command.

| Mode | Picks |
| --- | --- |
| `--item <ref>` | test files naming the item or, for an iteration, any of its tasks |
| `--diff <base>` | changes since the merge base with `<base>`, plus uncommitted and untracked files. Picked: changed test files; test files that a `map` rule derives from a changed file and that exist; test files naming an open item whose `scopes` (`<repo>:<glob>`) cover a changed file. Changed files that match `full_triggers` switch to the full suite. Files nothing covers are listed in `unmapped` |
| `--full` | the repo's full-suite command |

An empty selection is an error (`empty_selection`), never a pass. With `--item` it means the tests aren't written yet. With `--diff`, cover each `unmapped` file with a test, a `map` rule or an item `scopes` entry, or run the full suite and say why.

## The full suite

Each repo sets `full_suite` in its test config:

| Value | Meaning |
| --- | --- |
| `on_merge` (default) | run the full suite before any merge into a main branch (the repo's main or a personal main), and after merging parallel sub-branches |
| `manual` | only when someone asks |
| `scheduled` | on `schedule` (e.g. `daily`, `weekly`, or a 5-field cron expression), configured via `loome init --test-trigger` or `delivery.py test trigger --repo <r> [--mode agent-cron\|launchd\|cron\|manual] [--repo-dir <path>]` (print-only) |
| `never` | never; the reason belongs in the project's notes |

`delivery.py test policy --repo <r> --trigger merge` answers whether a full run is required. When the full suite already fails on the base commit, record a full run there too. That run's failures are the baseline: list them in the merge report, and they don't block. Any new failure blocks. The records keep counts and a short tail, so compare the failing test names in the two runs' full logs (`log`).

### Scheduled full-suite trigger (print only — never install automatically)

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| TT-1 | Trigger setup is offered only when a repo sets `full_suite: "scheduled"` or when the user asks to configure or change it (silent otherwise) | Init / trigger setup | Must-fix |
| TT-2 | `agent-cron` (host scheduled task running `commands.full` and recording any failure or newly skipped test in `loome intake`) is recommended as the default; `launchd`, `cron`, and `manual` are optional alternatives | Init / trigger setup | Suggestion |
| TT-3 | Output is strictly print-only; neither `loome init --test-trigger` nor `delivery.py test trigger` installs OS plists, crontab entries, or host schedules automatically | Init / trigger setup | Must-fix |

- **During setup:** `loome init` checks `.loome/config/project.json` for repos with `full_suite: "scheduled"`, defaults to `agent-cron` (override with `--test-trigger agent-cron|launchd|cron|manual` or `test_trigger` in `--answers`), saves the choice clone-locally, and prints a concise setup note.
- **Manual reconfiguration:** run `python3 -B <loome>/core/delivery-workflow/delivery.py test trigger --repo <r> [--mode agent-cron|launchd|cron|manual] [--repo-dir <path>]` to print the structured prompt, `launchd` XML plist + `launchctl` command, `crontab` entry, or on-demand instructions.

## Recording runs

`delivery.py test run` selects, runs the command in the checkout, and records a `testrun` record (alias `TR-…`) linked `verifies` to each item.

The record holds:
- repo, mode, items, base, files, command;
- exit code, counts (from the repo's `count` pattern), outcome (`passed`, `failed`, `no_tests`, `error`) and `expect` (`pass`, or `fail` for a red run);
- commit and dirty flag, duration, the last 30 lines of output, the full log under `<requirements workdir>/test-runs/`;
- `trigger`, `by`, and `transcript` (the session or transcript reference).

A run passes only with exit code 0 and at least one non-skipped test. A run whose count can't be read is `no_tests`, which doesn't pass. A non-zero exit is `failed` when the count shows failing tests (or, with no failure count, any counted tests). It is `error` when no test failure was counted, such as a crash before the tests, a timeout, or only errored tests. A red run (`--expect fail`) meets its expectation only as `failed`, and, when the count has a failure figure, only with failures. `test record` stores a `passed` run with no counted tests as `no_tests`.

`test run` exits 0 whenever the run was recorded, including when the tests failed. Read `outcome` and `met_expectation` in the envelope; a missed expectation also adds a warning.

`delivery.py test record` records a run made elsewhere: CI, an E2E suite on the test environment, or a manual check. Pass `--env` and `--log` (a path or URL).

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
| `full_suite`, `schedule` | the full-suite policy above |

Commands run in the checkout given by `--root` (default: the current git top level). Recipes for common runners are in `adapters/test-runners/README.md`.

## Mirroring to a task platform

The test code is the source of truth. A project whose platform keeps test cases (its requirements adapter) may mirror acceptance-level cases and one result per release, after the user confirms the write. Unit-test runs are not mirrored. The platform IDs go on the loome record as external links.
