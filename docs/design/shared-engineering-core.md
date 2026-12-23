# Shared engineering core: one verification loop for business code and the harness

**Status: decided 2026-11-30, not built yet.** The user answered Q1–Q5 in §6; the answers are recorded in decisions.md, "2026-11-30 (shared engineering core: the user's answers)". Q3 changed the selection: no random sample; tests and selection follow the [test-selection rubric](test-selection-rubric.md) (§4.4). Building follows the migration steps in §5, each its own work item. Drafted 2026-11-30.

**Basis.** The user, 2026-11-30, as relayed by the session that asked for this proposal: business code and the harness share basic engineering concepts (for example a bug repro becomes a regression test; a small tweak runs only the tests it affects, not everything). Manage the common ones together, let the differences stand alone, and find a way to do it in loome. Also: an optional human-in-the-loop gate before a fix is released. The user's answers to §6 are quoted verbatim under "用户原话" in decisions.md, "2026-11-30 (shared engineering core: the user's answers)".

**Sources read.** loome: [principles](../principles.md), [decisions index](../decisions.md), [core/README.md](../../core/README.md), [delivery-workflow](../../core/delivery-workflow/README.md) and its docs [tests.md](../../core/delivery-workflow/docs/tests.md), [test-rubric.md](../../core/delivery-workflow/docs/test-rubric.md), [bug-workflow.md](../../core/delivery-workflow/docs/bug-workflow.md), [stages.md](../../core/delivery-workflow/docs/stages.md), [iteration-record.md](../../core/delivery-workflow/docs/iteration-record.md), the skills [development-workflow](../../core/skills/development-workflow/SKILL.md) and [following-development-process](../../core/skills/following-development-process/SKILL.md), [core/bench/README.md](../../core/bench/README.md), and `dev/bench/SPEC.md` on branch `feat/ab-bench` (cd6a324). Workspace (read only): `modules/delivery-workflow/docs/bug-workflow.md`, `project/research/harness-skills-framework/eval-loop.md` §6.1, §7 and §12, `local/research/coding-benchmark-survey/README.md`.

## 1. Summary

Today loome has two verification loops that solve the same problems with different words:

- **Business side** (`core/delivery-workflow/`): intake → reproduce → red run → fix → `test run --item` / `--diff` → full suite on merge → human acceptance → release. Tests are deterministic, run by a command, recorded as `testrun` records.
- **Harness side** (`dev/bench/` plus eval-loop §7 and §12): problem → bench task with a bad transcript → fails before the fix → fix in loome → select tasks by `exercises` plus a random sample → staged runs (stage 0, screen, full K=5, held out) → optional human gate → regression set. Trials are stochastic, run by an agent, recorded in a spool.

The proposal: one **shared core** that owns the vocabulary, the loop, the selection rule, the gate rule and the run-record shape, inside `core/delivery-workflow/` (no new top-level group); and two **runner adapters** that own what really differs: the existing command runner (business repos and loome's own unit tests) and the bench runner (agent trials, in `dev/bench/`). Each concept in §2 gets exactly one definition in the core; each difference in §3 stays in its adapter.

## 2. Inventory of shared concepts

"Today" columns say where each concept lives now. "Gap" is what the shared core would add or settle.

| # | Concept | Business side today | Harness side today | Gap |
| --- | --- | --- | --- | --- |
| 1 | **Issue intake** | [intake.md](../../core/delivery-workflow/docs/intake.md): one `work_item` queue (`status: intake`), `source` + `ref` on linked private `feedback`, `type: bug`, rules, promoted in-place or via `parent` tree. Bugs routed by owner ([bug-workflow.md](../../core/delivery-workflow/docs/bug-workflow.md) step 2): loome's own to its GitLab mirror | eval-loop §12.1 step 1: user corrections, repeated prompts or "continue", bench failures, repros, all as work items; `source=telemetry` for fingerprint-grouped signals (not implemented). §7.1: weekly mining into a review queue | Already the same queue on paper. Settle that harness problems are work items with `repos: ["loome"]` and `ref` = the session id, and that bench failures enter the queue, not a separate list |
| 2 | **Repro evidence** | `work-item repro` (script or failing test + environment); then a red run `test run --item <bug> --expect fail` (TD-4) | The original session's transcript becomes `gold/bad`, which the grader must reject; the new task must fail on the current loome before the fix (§12.1 steps 2 and 4) | One concept, "red evidence": a recorded run that fails on the case, for the right reason, before the fix. The harness side has no recorded red run today, only the grader self-check |
| 3 | **Regression case kept after the fix** | The repro test stays in the suite, `red_then_green: true` (TD-5); the test carries the bug's alias | §12.1 step 7: the task joins the regression set; §7.3: tasks agreeing for 3 rounds move to the regression set (monthly) | Same idea, two meanings of "regression set": business = "stays in the suite", bench = "a cheaper, less frequent pool". The core should name both: **kept** (always eligible for selection) and **retired to the regression pool** (run on a schedule) |
| 4 | **Candidate fixes compared by a small benchmark** | bug-workflow step 4 and the `fix_decision` evidence: two or more candidates, each with its benchmark result, or `skip_reason` | A/B of two harness variants on selected tasks (eval-loop §6, §7.2); the loome-vs-workspace A/B is the large instance | Same evidence shape works for both. The harness "result" is a paired difference with a CI instead of pass/fail counts |
| 5 | **Test selection** by what a change touches + random sample + full run before release | `test select --diff`: changed test files, `map` rules, item `scopes`, `full_triggers`, `unmapped`; full suite by `full_suite` policy (`on_merge` default). **No random sample** | §12.3: tasks whose `exercises` (`rules/…`, `skills/…`, `hooks/…`, `cmd:…`) meet the changed files, plus 2–3 random tasks, plus stage 0; full 24+ tasks × K=5 only before a replace/promote decision. §7.3: tasks that disagreed last round always run | One selection rule by the test-selection rubric (§4.4): coverage (`map`, `scopes`, `exercises`), triggers that force a full run, "last run disagreed / failed" cases, the main-usage smoke set and risk-tagged cases. No random sample (Q3) |
| 6 | **Staged verification** | item run → diff run → full on merge → release verification on the test environment ([tests.md](../../core/delivery-workflow/docs/tests.md), "Where it is checked") | stage 0 probe → smoke/screen K=1–3 → validate → held out → promote (eval-loop §7.2; SPEC "Budget": calibration, screen, full, Codex held out) | One skeleton: an ordered list of stages, each a selection + a pass condition, cheapest first, stop at the first failing stage |
| 7 | **Release gate with optional human review** | Phase gates in [stages.md](../../core/delivery-workflow/docs/stages.md); `human_acceptance` before `accepted`; `delivery.policies.human_acceptance_before_merge`. loome's own main: `dev/check.sh` PASS + independent agent review, no human | §12.2 proposal: `review_gate = "required" \| "auto"` per item, project default, can be switched off; required for session-derived tasks and rule/skill/hook fixes | One gate rule, `review_gate`, configured once and read by both sides (§4.5). Today the business switch and the proposed harness switch are two different keys for the same idea |
| 8 | **Flake handling** | **None.** A failing run is `failed`; no rerun, no quarantine | Native: K repeats; "unstable tasks" (A split across K) listed apart (SPEC "Report" 5); tasks whose reference solution is unstable are not admitted (§7.1) | A shared definition of flaky (same case, same versions, both outcomes) and a shared quarantine list. The business side gains a rerun-once rule; neither side may use a flaky pass as red or green evidence |
| 9 | **env_error vs failure** | `testrun.outcome`: `failed` vs `error` (crash before tests, timeout, only errored tests) and `no_tests` | `exit: env_error`; a grader crash is env_error; quota limits are env_error and stop the batch; env errors are kept out of success numbers and reported apart | Same three-way split already exists on both sides with different names. Fix one enum and an `error_class` (§4.2) |
| 10 | **Versioning of tests and graders** | The test code is versioned with the repo; `testrun` records `commit` and `dirty`; evidence is bound to fingerprints (`delivery.py snapshot`) | `task_checksum`, `bench_commit`, grader hashes; arm `fingerprint.json`; every stored spool is re-graded when a grader changes; `freeze_manifest` before a confirmatory run (survey improvement 2) | Every run records two versions: the **subject** (code or harness under test) and the **cases** (tests, tasks, graders). Re-grading is a bench-only operation (§3) |

## 3. Real differences that stay separate

These are not to be unified. Each lives only in its adapter, and the core must not grow a field for it.

| Difference | Business side | Harness side | Where it stays |
| --- | --- | --- | --- |
| Determinism | One run decides; a failure is a fact (flakes are the exception) | Each trial is a sample; a verdict needs K repeats, two arms, per-task means and a CI over tasks; non-inferiority margins; pass^k | bench adapter: K, arms, statistics, pre-registration, the verdict criteria (eval-loop §11.3) |
| Cost | Seconds to minutes of CPU | Subscription quota, minutes per trial; nightly batches with `--max-runs` | bench adapter: budget and scheduling |
| What is graded | Assertions in the test code, exit code and count | Graders read transcripts, final files and stub logs; safety checks on every trial | bench adapter: graders, `safety.py` |
| Fixtures | The repo at a commit plus its test setup | Harness state: built arms, fake HOME, host config, imported records, `setup.sh` and post-setup re-derive | bench adapter: arm builder |
| Data sensitivity | Tests use fake data (TD-11) | Tasks come from real sessions and need desensitization and a human look before admission | bench adapter: admission review (it also drives the default `review_gate` for new tasks, §4.5) |
| Held-out sets | None needed | Held-out tasks, never used for tuning, for promotion decisions | bench adapter: `split` |
| Grader validity | Tests are reviewed as code (TD-3) | Gold / no-op / bad / alt self-checks in each built arm; re-grading old spools | bench adapter |
| Where cases live | In the business repo, beside the code | In the private `loome-bench` repo, never in loome | each adapter's config |
| Trace to the item | The alias in the test text, found by scanning | `source` in `task.toml` | each adapter maps it to the core's `traces` (§4.1) |

## 4. Proposed structure

### 4.1 Vocabulary (core)

| Term | Meaning | Business instance | Harness instance |
| --- | --- | --- | --- |
| **case** | the smallest thing that passes or fails | a test file (selection is file-level today) | a bench task |
| **covers** | path globs a case exercises | `map` rules and item `scopes` | `exercises` in `task.toml` |
| **traces** | the work items a case proves | aliases in the test text (`[IT-…]`) | `source.issue` / `traces` in `task.toml` |
| **selection** | the cases one run executes, each with its reason | `test select` output | the task list for a batch |
| **run** | one execution of a selection on one subject version | a `testrun` | one batch (`run_matrix.py` invocation), with K × arms trials inside |
| **trial** | one attempt of one case inside a run | (none; one run = one trial per case) | one agent session |
| **outcome** | `passed`, `failed`, `no_tests`, `error` | as today | `env_error` maps to `error` |
| **stage** | a named selection + pass condition in an ordered list | item, diff, full, release | probe, screen, full, held out |
| **red / green** | a run expected to fail before a fix / pass after it | `--expect fail` / pass | the new task on current loome / on the fix |
| **stability** | `stable`, `flaky`, `quarantined` | new | "unstable task" |
| **gate** | the condition to release: mechanical checks + `review_gate` | phase gates | promote / merge to loome main |

### 4.2 Record types (core)

No new store kind is proposed. The existing `testrun` kind ([core/store/README.md](../../core/store/README.md)) becomes the run record for both runners, with added fields:

- `runner`: `command` (default) or `bench`;
- `subject`: `{commit, dirty, fingerprint}` (fingerprint = the arm fingerprint for the bench);
- `cases_version`: the business repo commit, or `{bench_commit, task_checksums, grader_hashes}`;
- `error_class` when `outcome` is `error`: `env`, `timeout`, `quota`, `grader`, `crash`;
- `flaky`: case names that passed and failed within this run;
- bench only, opaque to the core: `stochastic: {k, arms, verdict, report}` with the report path and sha256, never the trials themselves.

Trials stay in the bench spool (`trials.jsonl`), as now. Importing them as `trial` records (eval-loop §6.1) stays deferred; the `testrun` summary is enough for gates and evidence. The `fix_decision` and `regression_test` evidence keys ([bug-workflow.md](../../core/delivery-workflow/docs/bug-workflow.md), "Evidence") apply unchanged to harness fixes, with `TR-…` aliases of bench runs in `runs`.

### 4.3 The loop (core)

```mermaid
flowchart TD
  subgraph core [Shared core: core/delivery-workflow]
    I[Intake item: kind bug, source, ref] --> R[Red evidence: case fails before the fix]
    R --> K[Case kept: traces the item, covers its paths]
    K --> C{More than one plausible fix?}
    C -- yes --> B[Compare candidates on the selected cases: fix_decision]
    C -- no --> F[Fix, skip_reason recorded]
    B --> F
    F --> S[Select by rubric SEL: covers ∩ change, full triggers, last failures, smoke set, risk cases]
    S --> V[Staged verification, cheapest stage first]
    V --> G{review_gate}
    G -- auto --> M[Mechanical gate checks pass]
    G -- required --> H[Person reviews cases, diff, before/after result]
    H -- returned --> F
    M --> L[Release]
    H -- approved --> L
    L --> P[Regression: case stays eligible; may retire to the scheduled pool]
  end
  S -.-> CR
  S -.-> BR
  subgraph adapters [Runner adapters]
    CR[command runner: business repos, loome dev/tests; adapters/test-runners recipes]
    BR[bench runner: dev/bench, loome-bench tasks, K trials × arms]
  end
  CR -.-> T[(testrun records)]
  BR -.-> T
  T -.-> V
```

The core decides **what** to run, **in which order**, **what counts as passed** and **whether a person must look**. The adapters decide **how** to run a case and **how** to turn its raw result into an outcome.

### 4.4 Selection (core, pure function)

Selection follows part B of the [test-selection rubric](test-selection-rubric.md) (SEL-1 to SEL-12); which tests a change must add follows its part A (TA-1 to TA-12). There is **no random sample** (Q3): the guard against missed selection is the smoke set, the risk cases, full runs by policy and the escape count, as in public test impact analysis.

One pure helper (beside the existing ones in `pure.py`), called by both runners:

1. Inputs: changed paths since the base; the cases with their `covers` and tags (`smoke`, `risk:<tag>`); the repo's `risk` path tags; `full_triggers` (and the bench's `global_surfaces`); `ignore`; the cases that failed, disagreed or were flaky in the last run of the same stage; quarantine.
2. A changed path matching `full_triggers` or `global_surfaces` selects the full set (SEL-1).
3. Otherwise the union of: cases whose `covers` meet a changed path and changed cases (SEL-2); dependents where the build tool gives them (SEL-3); last-run failures and disagreements (SEL-4); the `smoke` set (SEL-5); every case tagged with a risk tag a changed path carries (SEL-6).
4. Each selected case records the SEL IDs that picked it; the record also keeps the risk-tagged cases left out and the `unmapped` list (SEL-11).
5. Report `unmapped` changed paths, as today (SEL-7). Quarantined cases are never selected and are always listed (SEL-8).
6. An empty selection is an error, as today (SEL-12).

Full runs by policy (SEL-9) and the comparison of a full run's failures with the selected run's (SEL-10, `selection_escape` into intake) sit outside the helper, in the runners. The business command runner already does 2, part of 3 and 5; it gains the rest. The bench gets the whole rule instead of writing its own.

### 4.5 Gate (core)

`review_gate` decides whether a person must look before release. It never replaces the mechanical checks; it only adds a human step.

- `required`: the release evidence needs `human_review: {person, confirmed_at, version, scope: [cases, diff, results]}`, the same shape as `human_acceptance`. A returned review records the reason and sends the item back to the fix or the case.
- `auto`: no human step; the mechanical gate (tests evidence, review by an independent agent, full run where required) is the whole gate. A failed mechanical check blocks; it is never turned into a question.
- Rules are evaluated like intake rules: the first match wins, then the default.

Implemented for acceptance as `delivery.policies.review_gate` ([stages.md](../../core/delivery-workflow/docs/stages.md#review-gate-who-accepts)): per iteration, with the project choosing the default; the keys `enabled`, `when.trigger` and `human_review` below were not built. The business default below is revised (2026-12-10, the user's words): a person accepts large business iterations only, loome accepts the rest; merging into a shared main still needs authorization.

Defaults (decided, Q2; decisions.md, "2026-11-30 (shared engineering core: the user's answers)"):
- business repos: `required` before merge to main, which is what `human_acceptance_before_merge: true` and following-development-process point 1 already say. That policy key becomes an alias of `review_gate` for `merge`.
- harness: a new bench task derived from a user session: `required` (desensitization and grading need a human look, eval-loop §7.1); a fix that changes rules, skills or hooks: `required`; a grader-only change whose self-checks pass and whose re-grade flips no verdict: `auto`; everything else: `auto`, which is loome's current practice (check.sh PASS + independent review, then fast-forward main).

### 4.6 Flakes (core rule, adapter detection)

- **Definition.** A case is flaky when, at the same subject and cases versions, it both passes and fails.
- **Command runner.** Option `rerun_failed: N` (default 1): rerun only the failed cases. Passing on rerun marks the run `flaky: [...]`, keeps `outcome: passed` with a warning, and opens an intake item (`kind: chore`) for the flaky case, deduplicated by case name.
- **Bench runner.** Flakiness is measured, not rerun: a case split across K in the baseline arm is `flaky` for that run, as the report already lists.
- **Both sides.** A flaky result never counts as red evidence (TD-4) or as the green half of `red_then_green`. A case flaky in two consecutive runs goes to `quarantine` by a recorded decision; quarantine is listed in every run and every merge report, so it cannot hide.

### 4.7 Adapters and how existing pieces map

| Existing piece | Becomes | Verdict |
| --- | --- | --- |
| `core/delivery-workflow/docs/tests.md`, `test-rubric.md` | the command runner's doc and rubric; the shared terms move up into a new core doc (`docs/verification.md`), which tests.md links | adapt |
| `core/delivery-workflow/testing.py` | the command runner; its selection logic moves into the shared pure helper | adapt |
| `adapters/test-runners/README.md` | unchanged: recipes for the command runner | reuse |
| `testrun` store kind | the run record for both runners (added fields, §4.2) | adapt |
| `bug-workflow.md` and the `repro`, `root_cause`, `fix_decision`, `regression_test`, `reporter_notified` evidence | unchanged, and now also apply to harness fixes | reuse |
| `gates.py`, `stages.md` | add `review_gate` and `human_review`; `human_acceptance_before_merge` becomes its alias | adapt |
| intake (`intake.py`, `intake.md`) | unchanged; harness problems and bench failures enter it (new source names via the bench adapter) | reuse |
| `core/bench/loome_bench.py` (transcript collection) | unchanged: a host-port helper the bench runner calls | reuse |
| `dev/bench/run/run_matrix.py`, `report/aggregate.py` | the bench runner: asks the core for the selection, writes one `testrun` summary per batch with `delivery.py test record --runner bench` | adapt (owned by the bench session; not edited here) |
| `task.toml` `exercises`, `split` | map to `covers` and to the regression pool / held-out split | reuse |
| eval-loop §12.3 selection text, §12.2 gate text | replaced by references to this core | replace |
| `dev/loome-project.json` | gains a second logical repo `loome-bench` with `runner: bench`, and loome's `review_gate` rules | adapt |

### 4.8 Config keys

In `.loome/config/project.json` (for loome itself, `dev/loome-project.json`). Existing keys are unchanged; new ones are marked.

```json
{
  "delivery": {
    "policies": {
      "review_gate": {
        "enabled": true,
        "default": "auto",
        "rules": [
          {"when": {"trigger": ["merge"], "repos": ["<business repo>"]}, "gate": "required"},
          {"when": {"origin": ["session"]}, "gate": "required"},
          {"when": {"changes": ["core/rules/**", "core/skills/**", "core/hooks/**"]}, "gate": "required"}
        ]
      }
    },
    "tests": {
      "<repo>": {
        "runner": "command",
        "files": [], "commands": {}, "count": "", "map": [], "full_triggers": [], "ignore": [],
        "full_suite": "on_merge",
        "risk": [{"glob": "<path glob>", "tags": ["authz", "money"]}],
        "rerun_failed": 1,
        "quarantine": [],
        "stages": ["item", "diff", "full", "release"]
      },
      "loome-bench": {
        "runner": "bench",
        "cases": "$LOOME_BENCH/tasks",
        "global_surfaces": ["core/router.md", "core/rules/**", "core/hooks/**", "AGENTS.md"],
        "schedule": "<cron expression>",
        "quarantine": [],
        "stages": ["probe", "screen", "full", "heldout"],
        "bench": {"k": {"screen": 3, "full": 5}, "arms": ["workspace", "loome"], "max_runs": 0, "criteria": "eval-loop §11.3"}
      }
    }
  }
}
```

- New: `policies.review_gate` (`enabled: false` switches the human step off everywhere: every gate is `auto`), `tests.<repo>.runner`, `risk` (path risk tags), `global_surfaces` (bench), `rerun_failed`, `quarantine`, `stages`, and the `bench` object, which the core passes to the bench runner unread.
- `policies.human_acceptance_before_merge: true` is read as a `review_gate` rule `{"when": {"trigger": ["merge"]}, "gate": "required"}` when `review_gate` is absent.
- `$LOOME_BENCH` is a machine path, so it resolves from the machine layer, not from the shared file (principle 1).

### 4.9 Classification check

- **No new top-level group.** The shared core is the verification part of `core/delivery-workflow/`, which already owns tests, bugs, gates and the `testrun` kind. A separate `core/verification/` would duplicate that category.
- **No new store kind.** `testrun` holds both runners' runs; trials stay in the bench spool.
- **No new adapter package.** The command runner is today's `testing.py` plus `adapters/test-runners/`; the bench runner stays in `dev/bench/` because task data is private and the bench is not installed (Q5).
- **`docs/design/`** is new: proposals awaiting a decision have no home (loome's decision records, project `loome`, hold only confirmed decisions). If the user prefers, this file moves into the store as a proposed `project=loome` decision record once decided.

## 5. Migration steps

Each step is its own work item with its own tests, under the development process. Steps 3–6 can run in parallel once step 2 is written; step 7 waits for the bench session's current work.

1. **Record the decision.** The user's answers to §6 are recorded as `project=loome` decision records (`docs/decisions.md`), linked to the related benchmark-and-eval decisions, with the user's words verbatim in `user_words`.
2. **Core doc.** Write `core/delivery-workflow/docs/verification.md` (vocabulary, loop, selection, gate, flakes, versions). Point tests.md, bug-workflow.md, stages.md and the development-workflow skill at it; move no rules yet.
3. **Shared selection.** Extract the selection into a pure helper following SEL-1 to SEL-12 (§4.4): risk tags, the smoke set, last failures and SEL reasons in the record; keep `testing.py` behaviour identical for a repo with no tags or risk config. Part A of the rubric joins test-rubric.md. Tests in `dev/tests/`.
4. **Run record fields.** Add `runner`, `subject`, `cases_version`, `error_class`, `flaky` to `testrun` writes and to `test record` (`--runner`, `--fingerprint`, `--cases-version`).
5. **Flakes.** `rerun_failed` and `quarantine` in the command runner; TD-4/TD-5 reject flaky runs; the rubric gains one check.
6. **Gate.** `review_gate` and `human_review` in `gates.py` and `stages.md`; `human_acceptance_before_merge` as alias; config example updated. loome's own merge rule in AGENTS.md gains one line: when the gate is `required`, the user confirms before the fast-forward.
7. **Bench adapter** (bench session, after its open work): `exercises` on every task, a case listing for the core's selection, one `testrun` summary per batch, intake items for failing regression tasks. The bench's own statistics, arms and graders are untouched.
8. **Workspace text.** eval-loop §12.2–12.3 are rewritten to cite this core (workspace edit, by the session that owns it).

## 6. Decisions needed from the user

Each has a recommendation; the first four are framework-wide, so they are the user's (asking-the-user rule).

| # | Question | Recommendation | Why |
| --- | --- | --- | --- |
| Q1 | Adopt one shared core (vocabulary, loop, selection, gate, run record) in `core/delivery-workflow/`, with a command runner and a bench runner as adapters? Alternative: share only a glossary doc and keep two implementations | **Adopt**, in `core/delivery-workflow/` | The two loops already have the same steps; one selection and gate rule means a fix to either applies to both, and the bench stops reinventing selection |
| Q2 | `review_gate`: one key with rules, replacing `human_acceptance_before_merge`, with the defaults in §4.5 (business merge `required`; harness `required` for session-derived tasks and rule/skill/hook fixes, `auto` otherwise), switchable off with `enabled: false`? | **Yes, with those defaults** | It is the user's requested optional gate, in one place. Note: rule/skill/hook fixes are most loome fixes, so this adds a human step to most loome merges; choose `auto` there if that is too many (principle 2) |
| Q3 | ~~Random sample for deterministic business tests: default `sample: 0`, bench default 3?~~ **Decided otherwise:** no random sample. Which tests a change adds and which cases a run includes follow a rubric covering at least main usages, complex logic and vulnerable parts, written from a survey ([test-selection-rubric.md](test-selection-rubric.md)) | (was: business 0, bench 3) | The bench's lack of a cheap full run is covered by the smoke set, full runs on global surfaces, scheduled full runs and the escape count (SEL-1, SEL-5, SEL-9, SEL-10) |
| Q4 | Flakes: rerun failed tests once, mark flaky, never count a flaky result as red or green evidence, quarantine by recorded decision, list quarantine in every report? | **Yes** | Business has no flake rule today; this is the minimum that keeps red-then-green honest |
| Q5 | Keep the bench runner dev-only in `dev/bench/` (tasks private, not installed), with the core defining the port so it can move later? Alternative: install a generic bench runner so projects can bench their own agent skills | **Dev-only for now** | Only loome benches today; installing it would ship tool-specific code (the Agent SDK) and imply desensitization tooling that does not exist yet |

Smaller choices the agent will decide by recommendation unless the user objects: reuse `testrun` rather than a new kind; trials stay in the spool; the rubric's thresholds (complexity, hotspots, mutants per file) start as written and are tuned after a trial run; flaky intake items are `kind: chore`.

## 7. What would make this design wrong

- **Coverage selection does not work for the harness.** Always-on rules and the router affect every task, so `exercises` may miss regressions far more than a `map` rule misses business tests. Sign: a full run catches failures the selection skipped (the `selection_escape` count, SEL-10). If that happens more than rarely, harness selection should be "stage 0 + full screen" and only the vocabulary and gate are shared.
- **The shared selection grows bench-only branches.** If the pure helper needs many runner-specific cases, the loops share words, not logic; then keep one doc and two implementations (the Q1 alternative).
- **The gate costs more human time than it saves.** If `required` reviews queue up or are rubber-stamped, principle 2 says turn them to `auto` with better mechanical checks; if `auto` lets bad harness releases through, the defaults are too loose.
- **Business projects need stochastic verification too** (for example a project that ships its own agent skills). Then the bench runner belongs in the installed core (Q5 reversed), and §3's split moves.
- **One `testrun` per batch hides what the gate needs.** If gates or reviews must cite individual trials, a `trial` kind is needed after all, with the spool-import concurrency issue eval-loop §6.1 describes.
- **Flake reruns mask real intermittent bugs** (races, ordering). If a quarantined case later turns out to be a real bug, the rule should open a bug item, not a chore.
