# Rubric: test coverage, chain fidelity and authoring completeness

Pass/fail checks for whether a change's tests thoroughly verify the real feature or bugfix chain instead of producing a mocked "illusion of green". The agent applies them during planning and implementation (`development-workflow`); the reviewer hands this document to one independent review agent (`reviewing-changes`, trigger table), kept separate from [test-rubric.md](test-rubric.md) (`TD-1`..`TD-12`) so each review agent stays within the 25-clause IFScale limit.

Basis: `docs/decisions.md` (loome decision records), "2026-11-30 (shared engineering core: the user's answers)" (Q3) and "2026-12-01 (chain-level test coverage, benchmark-gated rubric rollout, and workspace test config)"; benchmarked against monolithic and condensed variants in `dev/bench/test_coverage_rubric/`.

## Sources

- Testing Trophy (Kent C. Dodds) and Sociable vs Solitary tests (Martin Fowler): verify multi-module feature flows through real internal collaborators, mocking only external boundaries.
- Google Testing Blog ("Don't Overuse Mocks") and AI coding-agent testing studies: prevent over-mocked unit tests from hiding DTO, routing, SQL, auth, or state seams.
- Risk-based testing (ISTQB: equivalence partitioning, boundary values, decision tables, state transitions) and OWASP ASVS risk categories.
- Google mutation testing on changed covered lines (Petrović et al.) and Meta ACH fault-class killing.
- Agent eval design (Anthropic, OpenAI): both should-apply and should-not-apply tasks, outcome grading, pass^k consistency.

## Evidence each check reads

- The diff and changed production code (call chains, branches, state machines, external calls, risk-tagged paths).
- The test code in the diff (assertions, fixtures, mocks, tags).
- The coverage table in the requirement record or plan (verification layers, mock boundaries, uncovered seams).
- Repo `delivery.tests.<repo>.risk` path tags (when configured).

## Chain coverage and mock discipline (TC)

When: P plan, D development, R review.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| TC-1 | Chain coverage: every multi-layer feature or bugfix flow (e.g., API/route → orchestration → persistence/state, or UI interaction → request contract → state → render) has at least one sociable/integration chain test exercising real internal collaborators across the changed seams, not only isolated unit tests. | P, D, R | Must-fix |
| TC-2 | Mock discipline: tests proving a feature or bugfix chain mock only external boundaries (third-party HTTP/RPC, network stub/MSW, clock, payment/external service) and never mock internal collaborators whose interaction the requirement depends on. | D, R | Must-fix |
| TC-3 | Bugfix seam layer: a bug's reproduction and verification match the exposed surface/seam where the defect was reported or manifested (preventing internal mocks from hiding wiring, parsing, serialization or contract bugs); when the root cause lies inside complex inner logic, pair it with inner unit/boundary cases. A UI-reported defect fixed in backend, config, or DB still requires real-UI verification proof per `DP-11`/`UV-1` (D-42c54d5c). | D, R | Must-fix |
| TC-4 | Layer and boundary plan: the coverage table declares the verification layer (`unit`, `integration-chain`, `e2e`, `agent` with evidence, or `manual` with the reason an agent cannot) and mock boundary for each acceptance criterion; any cross-repo or infrastructure-blocked seam is explicitly recorded as uncovered. | P, R | Must-fix |

## Authoring completeness (TA)

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| TA-1 | Main usage: every external behaviour the change adds or alters (API, page flow, command, a skill's main journey) has at least one main-path test asserting the result the user sees. `TD-1` counts acceptance criteria, `TA-1` counts behaviours; both apply. | P, D, R | Must-fix |
| TA-2 | Equivalence classes: each input class the changed code distinguishes (each valid class, each rejected class) has a case; a rejected class asserts the specific rejection (code, message), not only "throws". | D, R | Must-fix on `input`; else Suggestion |
| TA-3 | Boundaries: each threshold or limit in the change (numeric bounds, empty collections, maximum length, first and last page, time and time-zone edges, money precision) has cases at the boundary and on both sides. | D, R | Must-fix on `money`, `input`; else Suggestion |
| TA-4 | Complex logic: when a changed function exceeds the complexity threshold (cognitive ≥ 15 or cyclomatic ≥ 10) or combines three or more conditions, the coverage table lists each decision-table rule (each combination with a different result) with a case; for a state machine, each changed valid transition and at least one invalid transition. | P, D, R | Must-fix |
| TA-5 | Vulnerable parts: a change touching a risk tag has matching negative cases. `authz`: allow and deny, including cross-tenant access; `money`: rounding, negatives, duplicate submission and idempotency, refund or rollback; `data_exposure`: responses and logs carry no forbidden or sensitive field; `concurrency`: concurrent writes, retries, out-of-order arrival; `state`: illegal order and replay; `migration`: old data still reads and can roll back; `external_write`: no external write without consent. | P, D, R | Must-fix |
| TA-6 | Failure handling: each external call the change adds or alters (RPC, database, third party, MCP tool) has cases for failure, timeout and empty result. | D, R | Suggestion; Must-fix on a risk tag |
| TA-7 | Assertion strength: for the lines `TA-4` and `TA-5` cover, a mutation check shows the tests fail. With a mutation tool: only changed, covered lines (≤ 1 mutant/line, ≤ 7/file); each survivor is killed or marked irrelevant. Without one: the review agent writes 3–7 concrete wrong rewrites and names the test that catches each. | R | Suggestion; Must-fix on `authz`, `money` |
| TA-8 | Bug neighbourhood: beyond the repro of `TD-4`/`TD-5` and `TC-3`, neighbouring inputs in the same equivalence class or at the same boundary have cases. | D, R | Suggestion |
| TA-9 | Hotspots and shared code: a change in a hotspot (top 10% churn over 90 days above complexity threshold, or ≥ 2 bugs in 180 days) or in a function with ≥ 5 callers keeps existing caller behaviour under characterization tests. | D, R | Suggestion |
| TA-10 | Bench, both sides: a change to a skill's trigger description, the router or an always-on rule has tasks where it should apply and tasks where it should not, both covering the scenarios the change affects. | P, D, R | Must-fix |
| TA-11 | Bench, gradable: a new bench task has a reference solution or known passing transcript, grades outcomes rather than step order, has a second confirmation of grading, and is desensitized when derived from a user session. | D, R | Must-fix |
| TA-12 | Bench, consistency: tasks tagged `external_write`, safety or permissions are judged by `pass^k`, others by pass rate; `K` and the judgement are written in the task, not chosen at run time. | P, R | Suggestion |

## Not reported

- Boilerplate without branches, generated code, plain config constants and log statements.
- Missing tests in old code outside this change's scope (list as an out-of-scope finding).
- A repo with no test framework when the requirement did not ask to add one (report as a verification limit and list manual verification performed).
- `TA-10`..`TA-12` on pure business-repo changes with no harness/bench scope (mark not applicable).

## How to report

Give a conclusion for every clause (`TC-1`..`TC-4`, `TA-1`..`TA-12`): issue / no issue / not applicable. Cite the clause ID, file:line, the missing seam or negative path, and a concrete test case to add.
