# Rubric: which tests a change adds and which cases a run includes

**Status: landed for command-runner and review workflow (2026-12-01); bench-runner adapter pending.** Part of the [shared engineering core](shared-engineering-core.md) (§4.4). Part A (`TA-1`..`TA-12`, alongside chain-fidelity clauses `TC-1`..`TC-4`) is live in [test-coverage-rubric.md](../../core/delivery-workflow/docs/test-coverage-rubric.md); Part B (`SEL-1`..`SEL-12`) for the command runner is live in `core/delivery-workflow/testing.py` and [tests.md](../../core/delivery-workflow/docs/tests.md) (benchmarked in `dev/bench/test_selection/` and `dev/bench/test_coverage_rubric/`). The thresholds below remain tunable from trial data.

Format as in [test-rubric.md](../../core/delivery-workflow/docs/test-rubric.md): ID | Check: passes when | When | Level. When: P plan, D development, R review, M before merge into a main branch (as in test-rubric.md), C on a schedule, S selection (before every run, by the selection function or the agent). Prefixes `TA-` and `SEL-` avoid `TD-`, `TS-` and the run alias `TR-`.

## Sources

The survey is kept in the workspace that asked for it (`local/research/auto-feedback-pipeline/R6-test-selection-rubric.md`). Main sources:
- Risk-based testing (ISTQB: risk = likelihood × impact) and the test design techniques: equivalence partitioning, boundary values, decision tables, state transitions.
- Complexity and hotspots: cognitive and cyclomatic complexity thresholds; change frequency × complexity (Tornhill, CodeScene); OWASP ASVS chapters for the vulnerable parts.
- Google's mutation testing on changed, covered lines (Petrović et al.); Meta's ACH (mutants for a fault class described in words, then tests that kill them).
- Microsoft test impact analysis: impacted tests, last failures and new tests, a full run on changes it cannot analyse, and a periodic full run to catch what selection missed. Nobody in the survey uses a random sample as that guard.
- Agent evals (Anthropic, OpenAI): regression and capability sets kept apart, tasks from real failures and main user journeys, "should" and "should not" cases, pass^k where consistency matters.

## Shared inputs (new config)

- **Risk tags**: `delivery.tests.<repo>.risk: [{"glob": …, "tags": [...]}]`, tags from `authz`, `money`, `data_exposure`, `input`, `concurrency`, `state`, `migration`, `external_write`. Paths are tagged once and extended in review. Bench tasks carry `tags` in `task.toml`.
- **Case tags**: `smoke` (the main-usage set) and `risk:<tag>` in a test's name or marker; bench tasks use `tags` and `journey`.
- **Complexity and hotspots**: a changed function with cognitive complexity ≥ 15 or cyclomatic ≥ 10 (when a tool reports it); a hotspot is a file in the top 10% of changes over 90 days that is also over the threshold, or a file with two or more bugs in 180 days. All configurable.
- **Global surfaces**: business `full_triggers`; the bench adds `global_surfaces` (always-on rules, the router, hooks, `AGENTS.md`, skill descriptions and trigger words).

## A. Authoring: tests a change must add (TA)

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| TA-1 | Main usage: every external behaviour the change adds or alters (API, page flow, command, a skill's main journey) has at least one main-path test at the smallest size that covers it, asserting the result the user sees. TD-1 counts acceptance criteria, TA-1 counts behaviours; both apply. | P, D, R | Must-fix |
| TA-2 | Equivalence classes: each input class the changed code distinguishes (each valid class, each rejected class) has a case; a rejected class asserts the specific rejection (code, message), not only "throws". | D, R | Must-fix on `input`; else Suggestion |
| TA-3 | Boundaries: each threshold or limit in the change (numeric bounds, empty collections, maximum length, first and last page, time and time-zone edges, money precision) has cases at the boundary and on both sides. | D, R | Must-fix on `money`, `input`; else Suggestion |
| TA-4 | Complex logic: when a changed function is over the complexity threshold, or a condition combines three or more terms, the coverage table lists each decision-table rule (each combination with a different result) with a case; for a state machine, each changed valid transition and at least one invalid one. | P, D, R | Must-fix |
| TA-5 | Vulnerable parts: a change touching a risk tag has the matching negative cases. `authz`: allow and deny, including cross-tenant access; `money`: rounding, negatives, duplicate submission and idempotency, refund or rollback; `data_exposure`: responses and logs carry no field they shouldn't; `concurrency`: concurrent writes, retries, out-of-order arrival; `state`: illegal order and replay; `migration`: old data still reads and can roll back; `external_write` (harness too): no external write without consent. | P, D, R | Must-fix |
| TA-6 | Failure handling: each external call the change adds or alters (RPC, database, third party, MCP tool) has cases for failure, timeout and empty result. | D, R | Suggestion; Must-fix on a risk tag |
| TA-7 | Assertion strength: for the lines TA-4 and TA-5 cover, a mutation check shows the tests fail. With a mutation tool (PIT, Stryker, mutmut…): only changed, covered lines, at most one mutant per line and seven per file; each survivor is killed by a new test or marked irrelevant (logging, boilerplate). Without one: the review agent writes 3–7 concrete wrong rewrites and names the test that catches each. | R | Suggestion; Must-fix on `authz`, `money` |
| TA-8 | Bug neighbourhood: beyond the repro of TD-4 and TD-5, neighbouring inputs in the same class or at the same boundary have cases, and the repro sits at the layer where the defect is (not only end to end for a unit-level error). | D, R | Suggestion |
| TA-9 | Hotspots and shared code: a change in a hotspot, or in a function called from five or more places, keeps the behaviour existing callers rely on under test (add characterization tests that pin the current output when missing). | D, R | Suggestion |
| TA-10 | Bench, both sides: a change to a skill's trigger description, the router or an always-on rule has tasks where it should apply and tasks where it should not, both covering the scenarios the change affects. | P, D, R | Must-fix |
| TA-11 | Bench, gradable: a new task has a reference solution or a known passing transcript; the grader judges the outcome, not the order of steps; a person or a second reviewer confirms the grading; a task from a user session is desensitized. | D, R | Must-fix |
| TA-12 | Bench, consistency: tasks tagged `external_write`, safety or permissions are judged by pass^k (all K trials pass), others by pass rate; K and the judgement are written in the task, not decided at run time. | P, R | Suggestion |

Not reported: boilerplate without branches, generated code, plain config constants and log statements; missing tests in old code outside the change (a finding outside scope, as in test-rubric.md).

## B. Selection: cases a run must include (SEL)

Replaces the seeded random sample. The rules are applied in order and their union is the selection; each selected case records the SEL IDs that picked it.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| SEL-1 | Full triggers: a change matching `full_triggers` (build files, lockfiles, test config, migrations, feature-flag definitions) or the bench's `global_surfaces` selects the full set; for the bench, all regression tasks (not held out), each at the configured K. | S | Must-fix |
| SEL-2 | Change coverage: cases whose `covers` (`map`, `scopes`, `exercises`) meet a changed path, plus changed or new cases. | S | Must-fix |
| SEL-3 | Dependents: for code other modules import or call, the callers' cases too (transitive dependents from the build tool when available; otherwise `map` and a reference search). | S | Suggestion |
| SEL-4 | Last failures: cases that failed, disagreed (bench: K trials split) or were marked flaky but not quarantined in the last run of the same stage. | S | Must-fix |
| SEL-5 | Main-usage smoke set: cases tagged `smoke` run every time (business: one per core user flow; bench: one regression task per core user journey). Membership is decided in review and kept in config or tags, never drawn at random. | S | Must-fix |
| SEL-6 | Risk cases: a changed path with a risk tag selects every case tagged with the same `risk:<tag>`, not only those whose `covers` meet the change, because such defects spread through shared validation, middleware or rules. | S | Must-fix |
| SEL-7 | Unmapped: each `unmapped` changed path is covered by a new case or mapping in this change, or the run is raised to the full set with the reason written (as TD-7); unmapped rule and skill files on the bench likewise. | S, R | Must-fix |
| SEL-8 | Quarantine visible: quarantined cases are not selected but are listed in every run and merge report (core design §4.6). | S | Must-fix |
| SEL-9 | Full runs: the full set runs by the `full_suite` policy (business default `on_merge`); the bench runs its full regression set at least on `schedule` and once before release. This, not a sample, is the guard against missed selection. | M, C | Must-fix |
| SEL-10 | Escapes: after each full run, its failures are compared with the selected run's failures for that commit (or the one before); a failure the selection missed is a `selection_escape`, which goes to intake and is fixed by a mapping, `covers`, a tag or the smoke set, never by a larger sample. | M, C | Suggestion |
| SEL-11 | Reviewable: the run record keeps each selected case with its SEL reasons, the count of risk-tagged cases left out and the `unmapped` list, so a reviewer can tell whether SEL-5 or SEL-6 missed something. | S, R | Suggestion |
| SEL-12 | An empty selection is an error. A selection of only the smoke set while mappings are missing is handled by SEL-7; a smoke pass does not replace it. | S | Must-fix |

## C. Mechanical or judged, and the two runners

| ID | Mechanical | Judged by the review agent | Command runner | Bench runner |
| --- | --- | --- | --- | --- |
| TA-1 | partly: does a changed public interface, route or command have a test file | does it assert what the user sees | unit, integration or E2E by size | the main-journey task of a skill or rule |
| TA-2, TA-3 | no (comparison operators and constants can be pointed out) | are the classes and boundaries complete | yes | tool-argument tasks, rarely |
| TA-4 | whether it applies (complexity threshold) | are the decision-table rules complete | yes | router and multi-condition rules: one task per combination |
| TA-5 | whether it applies (risk tag hit) | are the negative cases there | yes | external-write, permission, delete and send tasks |
| TA-6 | partly: new external calls can be searched | is failure handling tested | yes | MCP tool failure and stub-error tasks |
| TA-7 | with a mutation tool | without one, the agent's rewrites and answers | yes | counterfactual rewrites of the changed rule (drop a sentence, invert one): does the grade flip (inferred, no public precedent) |
| TA-8 | no | yes | yes | yes: variants of the same session |
| TA-9 | hotspot and caller counts | are the characterization tests enough | yes | always-on rules are the shared base; SEL-1 covers them |
| TA-10 | partly: did the change touch descriptions or trigger words | do the two sides match the scenarios | n/a | yes |
| TA-11, TA-12 | fields present | grading agreement, desensitization, a sensible K | n/a | yes |
| SEL-1, 2, 4, 5, 6, 8, 12 | yes, the pure selection function (§4.4) | — | yes | yes; "disagreed" in SEL-4 is bench only |
| SEL-3 | with a build tool; otherwise approximate | is the approximation enough | yes | usually n/a (rules have no import graph); SEL-1 covers it |
| SEL-7 | yes (listed) | is the reason sound | yes | yes |
| SEL-9 | yes (policy lookup) | — | `full_suite` | `schedule` and before release |
| SEL-10 | yes (compare failure sets) | which mapping to add | yes | yes: failed in the full run, not selected |
| SEL-11 | yes | were risk cases missed | yes | yes |
