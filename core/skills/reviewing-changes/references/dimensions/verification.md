# Tests and delivery evidence

Updated: 2026-11-29. Checks whether the tests can really verify this change, and whether requirement conformance, verification evidence and cross-repository delivery are complete. Mainly based on test code, requirement sources and records (including the recorded decisions), and build artifacts; enabled when the change contains features, tests or cross-repository delivery content.

Project configuration (`.loome/config/project.json` in the project repo, key `paths.<name>`, relative to the repo root unless absolute): `paths.project_rules` is the project's own rules doc (default `.loome/config/rules.md` when the file exists); `paths.release_handbook` covers release branches, environments, CI, SQL directory, version registry and change tickets. DV-8 to DV-10 take their project-specific details from these.

Sources: [Google: Tests](https://google.github.io/eng-practices/review/reviewer/looking-for.html) (tests should fail when the code is wrong, assertions simple and effective), [`pr-review-toolkit` pr-test-analyzer](https://github.com/anthropics/claude-code/tree/main/plugins/pr-review-toolkit) (behavior coverage, critical gaps), [Anthropic Prompting best practices](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices) (do not aim at passing tests), [VirtusLab Visdom](https://docs.visdom.virtuslab.com/visdom-code-review/what-it-catches) (circular tests), [xUnit Test Patterns](http://xunitpatterns.com/) and [tsDetect](https://testsmells.org/) (test smells); the delivery part comes from the development-process conventions in this handbook's [general standards](../standards.md); the corresponding standards are in each table.

Issues fall into two types: **code issues** block this commit; **delivery to-dos** do not block this commit, but block the corresponding test deployment, merge or release milestone, and are listed separately in the conclusion.

## Tests

| ID | Check | Corresponding standard | Default level |
|---|---|---|---|
| TS-1 | Circular test: asserts the mock's own return value without going through the logic under test | Local addition (VirtusLab: circular tests) | Must-fix |
| TS-2 | Modifying assertions, skipping (Ignored Test), deleting or loosening failing cases just to make tests pass, without stating the reason | tsDetect: Ignored Test; local addition (Anthropic: do not aim at passing tests) | Must-fix |
| TS-3 | Claims tests pass but has no result at all, or executed zero tests | Local addition (this handbook's general standards: verification evidence) | Must-fix |
| TS-4 | Key behavior of the change (including fixed defects) lacks tests, or the test would not fail when the code is wrong; a newly added wrapper method for an external call needs a test of its own logic, not relying only on mocks in the caller's tests | Google: Tests | Suggestion |
| TS-5 | Tests the behavior of a third-party library or framework rather than business code | Local addition (common item in LLM review skills) | Suggestion |
| TS-6 | Fragile Test / Erratic Test: depends on execution order, current time, external services (Mystery Guest) | xUnit Test Patterns: Fragile Test, Erratic Test; tsDetect: Mystery Guest, Sleepy Test | Suggestion |
| TS-7 | Incomplete evidence: results without the command, or counts that do not match this commit (such as counting existing tests from the same run as new) | Local addition (this handbook's general standards: verification evidence) | Suggestion |

Build artifacts (such as surefire reports) can support test results; check that their test names, counts and times match this commit.

Do not report: coverage gaps when the repository has no test infrastructure and the requirement does not ask for building it (state in the verification limits of the conclusion).

## Requirement conformance and delivery

| ID | Check | Type | Default level |
|---|---|---|---|
| DV-1 | Requirement conformance: check item by item the correspondence between requirement sources, acceptance criteria, linked cases and implementation and evidence, per [Requirement conformance and source re-check](../standards.md#requirement-conformance-and-source-re-check) | Code issue | Must-fix |
| DV-2 | Environment and side effects: the actual request targets, database, MQ, scheduled tasks and service registration behavior are as expected; environment verification did not call business write interfaces such as bulk sync | Code issue | Must-fix |
| DV-3 | Configuration changes: local-debug adaptations were mixed into shared repository configuration, rather than using an outer launcher, process arguments or configuration outside the repository | Code issue | Must-fix |
| DV-4 | Sensitive information: passwords, tokens, private keys, cookies, full authentication configuration or real user data saved in code, documents or review evidence | Code issue | Must-fix |
| DV-5 | Cross-repository linkage: the commits or MRs of the affected repositories are linked to each other | Delivery to-do | Suggestion |
| DV-6 | Cross-repository delivery: the actual commit combination, merge and deployment order, old/new version compatibility behavior and rollback steps are written down | Delivery to-do | Suggestion |
| DV-7 | Whole-chain acceptance: single-repository tests cannot replace cross-repository chain acceptance; chains not yet integrated are recorded as uncovered items | Delivery to-do | Suggestion |
| DV-8 | Commit message linked to the task platform: if the project's task platform defines a source-commit keyword, for requirements linked to it every commit message in the review scope contains the keyword of the corresponding item verbatim (how to obtain the keyword is in the project rules, `paths.project_rules`; see "Linking commits to the task platform" in `references/development-process.md` of the `following-development-process` skill) | Code issue | Must-fix |
| DV-9 | Database change SQL: when the change involves database structure or data, the SQL directory the business repository prescribes (see `paths.release_handbook`) has a SQL file for this version, its format follows existing files, it states the change content, and it is consistent with the table structure the code depends on (see "Backend database changes" in `references/development-process.md` of the `following-development-process` skill) | Code issue | Must-fix |
| DV-10 | Database change registration: the version number and change content are registered in the version registry document corresponding to this repository (see `paths.release_handbook`), the version number conforms to the project's naming convention; the production execution plan uses the same SQL; blocks the release milestone | Delivery to-do | Suggestion |
| DV-11 | Decision conformance: run `python3 -B <loome>/core/delivery-workflow/delivery.py decisions <iteration> --path <repo>:<path>` with one `--path` per changed file. (1) Each `findings` entry is settled: a superseded decision the iteration still links is replaced by its successor, a revised one is read with its reviser, a proposed one has the user's answer. (2) Decisions in force don't conflict: each `conflicts` entry, and any pair whose meanings contradict though their questions differ, is reported pending verification for the user, since a conflict between decisions is the user's to settle. (3) The diff obeys every decision in force: cite the decision by its `full_number` or `number` (its alias only when it has neither) and the file:line that breaks it | Code issue | Must-fix |
| DV-12 | Release & post-deploy tracking: when the diff introduces (1) new external domains / outbound hosts, (2) new environment variables or secret keys, (3) new async telemetry / reporting pipelines, (4) cutover DML / data migration scripts, or (5) temporary tables or code paths needing delayed cleanup, each item is classified and tracked using the hard split rule: items needing independent scheduling, an external reply, a separate release, or crossing release day are independent `work_item`s (`blocks_release`, `depends_on` + `blocks_completion`, or `depends_on` + `derived_from` + `unblock_delay`); remaining checks are declared in `release-checks.json` (`when: pre_release` or `post_deploy`, `mode: block` or `warn`, with read-only `verify`) | Delivery to-do | Must-fix |

Do not report: items the requirement record explicitly lists as uncovered and whose milestone has not yet been reached at the current stage (just list them as delivery to-dos, not as code issues).
