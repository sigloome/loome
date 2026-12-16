# Rubric: tests as the definition of done

Pass/fail checks for the [tests flow](tests.md). The agent applies them to its own work at the points in the "When" column. The reviewer applies all of them in review, as one review document handed to an independent review agent (the `reviewing-changes` skill, trigger table). An item is done only when every applicable check passes.

Score page and API timing separately with [speed-rubric.md](speed-rubric.md) against the same version and run evidence. TD success alone leaves applicable speed checks open.

## Sources

- Superpowers `test-driven-development` and `verification-before-completion` skills: test first, watch it fail for the right reason, no completion claim without fresh evidence. https://github.com/obra/superpowers
- ATDD and specification by example: one executable example per acceptance criterion, tagged with the story ID (Cucumber tags; https://cucumber.io/docs/cucumber/api/).
- "No test, no bug fix": the reproduction test fails first, then stays as the regression test (https://essentials.xebia.com/no-test-no-bugfix/).
- Test impact analysis: run the affected tests, fall back to the full suite on unknown changes, and run the full suite periodically (https://learn.microsoft.com/en-us/azure/devops/pipelines/test/test-impact-analysis).
- This handbook: the verification evidence rules and the review document `dimensions/verification.md` (TS-1 to TS-3 cover weakened, circular and zero-count tests, and aren't repeated here).

## Evidence each check reads

- The item's record: `acceptance`, `work_type`, `scopes` (`delivery.py data get <item>`).
- `delivery.py test status <item> --repo <repo>` output: test files, criteria, runs, `missing`.
- The `testrun` records (`delivery.py data get TR-…`): command, selection, counts, commit, dirty, outcome, transcript.
- The test code in the diff, and the coverage table in the requirement record.

## Checks

When: P plan, D development, R review, M before merge into a main branch, V release verification.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| TD-1 | Every acceptance criterion has at least one test naming `<alias>.AC<n>`, or the plain alias when there is one criterion. A criterion that can't be automated is marked `agent` in the coverage table (an agent ran the browser, device or screenshot check, with the evidence and where it is verified), or `manual` only when an agent cannot, with the reason and who verifies it. MC-6 exempts `manual` only with a stated reason. | P, R | Must-fix |
| TD-2 | The tests live in the repo's own framework, layout and style, and carry the item's alias in their name, tag or marker, so `test select --item` finds them. | D, R | Must-fix |
| TD-3 | Each test asserts the behaviour its criterion states: it would fail if that behaviour broke. A bug's red run, or a stated check of the assertion, shows it. | R | Must-fix |
| TD-4 | Bug: the reproduction test names the bug's alias, and a recorded red run (`--expect fail`) failed on the test's assertion before the fix, not on an error, an import or the environment. | D, R | Must-fix |
| TD-5 | Bug: after the fix, a recorded green run of the same tests passed, and the reproduction test stays in the suite (`red_then_green: true`). | D, R | Must-fix |
| TD-6 | The item's tests were run (`test run --item`) and the latest such run passed with total > 0, on the commit being claimed (not `dirty`). `test status` shows no `missing` entries. | D, R | Must-fix |
| TD-7 | The change's tests were run (`test run --diff <base>`) and passed. Every `unmapped` file is covered by a new test, a `map` rule or an item `scopes` entry, or the full suite ran with the reason stated. | D, R | Must-fix |
| TD-8 | Done, fixed or ready claims cite run aliases (`TR-…`) made after the last change, and the `tests` gate evidence lists them in `runs` (the gate enforces this for a `test run` record; a reviewer still checks what it cannot: that the run's selection fits the claim, TD-12). No claim rests on "should pass". A reviewer checks the run's `commit` against the claimed commit, and its `transcript` against the session making the claim. | D, R, M | Must-fix |
| TD-9 | When the repo's policy requires it for the trigger (`test policy --trigger merge`), a full run passed on the merge candidate. Failures that also fail in a recorded full run on the base commit are listed as baseline and don't block; compare the failing names in the two runs' logs. | M | Must-fix |
| TD-10 | Acceptance criteria marked E2E or manual have a recorded run on the test environment (`test record --env … --trigger release`) for the version being accepted. In a code review before that milestone, list it as a delivery to-do. | V (blocks the release milestone) | Must-fix |
| TD-11 | A test added for this item doesn't depend on test order, wall-clock time, real user data, personal credentials or production services. | R | Suggestion |
| TD-12 | A run's command and selection match what it claims: a "full" run ran the full-suite command, and an item run's files are the item's tests. | R | Suggestion |

## Not reported

- An item outside this change's scope that lacks tests. List it as an out-of-scope finding.
- A repo with no test framework, when the requirement didn't ask for one. Then TD-1 to TD-7 become "verification limit: no test framework". Name the manual verification done, and record setting up a framework as a follow-up item.
- Baseline failures already recorded on the base commit (TD-9).

## How to report

Cite the clause ID, the item by its `number` (with the alias its tests name; the alias alone when it has no number), the run aliases read, and `test status`'s `missing` lines. "Rubric passed" is written only with that evidence.
