# Development process

Applies to requirement development, integration, verification and handoff in which an Agent takes part. A business repository's internal conventions follow its applicable `AGENTS.md`; the project's release branches, environments and task platform are supplied by the user in project documents (`paths.release_handbook`, `paths.project_rules`). For `<loome>`, `<state-root>` and `paths.*`, see the SKILL.md of this skill.

## Session ownership

Use `python3 -B <loome>/core/delivery-workflow/delivery.py` before each command below. Use the hook's own session ID for S. Omit `--session S` when the host already exports the current session ID. Use sanitized titles, checks and proof references. Never store raw prompts, transcripts or credentials. A background run managed by the scheduler uses its existing run and issue instead.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| SF-1 | Match the project, task and scope first. Check `stops lookup --session S`, then verify the record. Run `stops track --session S --issue REF` on each work turn. For an independent slice of a release use `stops track --session S --parent ITERATION --title TITLE --criterion CHECK`. Omit the parent for new standalone work. Repeat `--criterion` for each check, also when an existing issue lacks checks. Only create authorized work. Keep existing intake and acceptance rules. Skip ordinary questions and status requests. | Before development, regression, or delegation | Must-fix |
| SF-2 | The owner keeps responsibility until verified or genuinely gated. Include the issue ref, authorization, limits, checks and evidence destination in every brief. A delegated test worker uses `stops track --session S --issue REF --role worker` and returns evidence to the owner. Interactive owners follow IS-1..4. After launch, record `stops progress REF --session S --stage delegated --evidence HANDLE` with a sanitized receipt. If no executor can start, use `pending_dispatch` with the blocker and retry condition. Return immediately, without polling. On a result or retry, renew tracking and collect proof. Neither handoff resolves a failure or a hard gate. Never leave a report-only worker as the sole owner of a repair. Only an explicit user limit makes the whole task `--role report`. | Delegation or an explicit test-only request | Must-fix |
| SF-3 | Record confirmed in-scope failures with `stops progress REF --session S --stage failed --case ID --evidence PROOF`. Preserve the failing test, fix the cause, record `fixed`, then `passed` with the same case ID after retesting the actual surface, version and conditions. Use a distinct ID per failing case. Repeat for new failures, including review findings. A worker reports failures and performs authorized repairs, while only the owner advances the case. A report-only owner documents findings without starting repairs. | A functional, performance or visual check fails | Must-fix |
| SF-4 | Even on a first pass, record `stops progress REF --session S --stage passed --evidence PROOF` for verified work. Review independently. Read `stops report --issue REF`, then record `stops progress REF --session S --stage done --met AC1 --evidence PROOF` with one `--met` per verified criterion. A report-only scope needs the report as proof. Local completion leaves normal business acceptance, status and release gates in force. | Before concluding a task | Must-fix |
| SF-5 | Continue all safe independent work. If the remainder needs a person, use `stops progress REF --session S --stage blocked --gate GATE --evidence REASON` and declare `[hitl:GATE]`. Record `working` with resolution evidence only after the gate clears. Respect pauses, account boundaries, user limits and protected operations. A continuation message grants no new permission. | Real blockers or resumed work | Must-fix |

## Standard development chain

Default order: **view and pick the requirement → map the repositories involved → verify repository configuration → create isolated worktrees → develop, review, test → release to the test environment → acceptance (by a person or by loome, per the review gate) → authorized merge to main → production release and verification → repository and branch wrap-up.** The task platform and the development method (e.g. Superpowers) are decided by project configuration.

| Stage | Actions and stage result |
|---|---|
| View and pick the requirement | On the project's task platform, confirm this requirement, the PRD scope and the acceptance conditions; before implementing, split or reuse the related tasks. Confirm scope only when genuinely unclear or ambiguous; once authorized, proceed directly through repository mapping, readiness, worktrees, development, review and tests without pausing between stages to ask whether to continue (`<loome>/core/rules/asking-the-user.md`). |
| Map the repositories | From the PRD, the project's repository registry and the source, list the relevant repositories, call relations and each one's tasks; maintain a single entry point in the requirement record. |
| Verify repository configuration | Read the applicable `AGENTS.md`; re-check repository path, access rights, remote and baseline, existing changes, toolchain, dependencies and runtime configuration. Record readiness results and blockers; do not treat historical snapshots as current evidence. |
| Create isolated worktrees | Every repository taking part in development works in its own worktree, with different requirements isolated from each other; repositories used only for reading need no worktree. Register path, branch and baseline. A large requirement may be split into an integration worktree plus several child worktrees developed in parallel; see [parallel development](parallel-development.md). |
| Develop, review, test | Complete clarification, design, planning and implementation by the project's chosen development method, while following the target repository's own specs, requirement docs and tests (see [Follow the target repository's specs and tests](#follow-the-target-repositorys-specs-and-tests)); before cross-file changes, declare the scope per `<loome>/core/rules/change-scope.md` and make only necessary changes and their direct consequences. Combine TDD, problem diagnosis, code review and verification; before committing, complete an independent-Agent review under the project's review standard with must-fix items cleared; before pushing or opening an MR, do one more cross-review of the whole branch (see "Whole-branch cross-review before pushing and opening an MR" in the review flow of the `reviewing-changes` skill); fix review findings and run the necessary tests, builds and integration. |
| Release to the test environment | Once local development, review and necessary verification are done, check the target test branch and deployment rules against the project's release handbook, release, and verify the actual version, pipeline and business flow; the requirement record keeps the commit combination and what was not covered. |
| Acceptance | The review gate (`<loome>/core/delivery-workflow/docs/stages.md`, "Review gate") says who accepts. `auto`: an agent that did not implement the work verifies every acceptance criterion on the deployed test version and records the verdict and evidence; do not ask the user to accept. `required` (large business iterations): provide the test entry, acceptance scenarios, deployed version and verification results, and wait for a human to confirm acceptance and the scope of the later merge and release; record who confirmed, when, and for which version. On failure or changes, go back to develop, review, test and test deployment, and re-confirm the affected versions. |
| Merge to main | After acceptance and with authorization for the merge, merge into main through each repository's prescribed MR/review and permission flow; verify the actual merge state and commits; "MR created" or "mergeable" is not "merged". |
| Production release and wrap-up | After merging to main, deploy to production per the release scope confirmed this time and the release handbook; verify pipeline, online version and the necessary business scenarios; complete the requirement record and the task platform status, and keep the rollback basis. Merged to main does not mean released. |
| Repository and branch wrap-up | After the requirement is done, integrate the collaboration repository's changes per project convention; switch business repositories back to main and pull the remote; after checking delivery and material preservation, clean up this requirement's local branches and worktrees, recording the result and the reasons for anything that could not be cleaned. |

Once a branch is complete and verified (tests pass, independent-review must-fix items cleared), it is merged automatically with no per-time asking:

- A repository whose main branch you control (such as the project's coordination repo and the harness repo itself; the project rules, `paths.project_rules`, may list them) is merged straight into main. The harness repo goes through `delivery.py self-apply`, safety paths included; the report names the changed ones.
- A repository whose main is controlled by others and needs MR and permission approval is merged by default into the personal main branch `<prefix>/<username>/master` (default prefix `loome`, i.e. `loome/<username>/master`; `<prefix>` may be overridden per repository in `.loome/config/`, and the username is derived as `paths.project_rules` defines), where unmerged work is integrated and tested together; actually entering the repository main still goes through the acceptance, merge authorization and MR flow below. On each sync with upstream main, the personal main branch is rebuilt from upstream main plus the unmerged session branches (`merge --no-ff` of each unmerged session branch onto fresh upstream main, rather than accumulating merges) and pushed automatically (`--force-with-lease`) via `python3 -B <loome>/core/delivery-workflow/delivery.py personal-main sync --repo <path>`, so conflicts resolved on session branches are not resolved twice and colleagues or other machines can fetch the integrated commits; archival of old tips (`--archive`) and SHA reconciliation follow the provenance design when enabled.
- Pushing shared upstream branches (`main`/`master`, test-release, release and production branches, and any shared branch `DP-8` does not cover) is still judged by `<loome>/core/rules/asking-the-user.md`; a development branch several people share follows [DP-5..DP-8](#shared-development-branches); pushing the user's own personal main branch `<prefix>/<username>/master` via `delivery.py personal-main sync` runs automatically unless `--no-push` or `"personal_main": {"push": false}` / `"sync": {"push": false}` is set in `~/.loome/config/loome.json`.

For business requirements, acceptance is a required node after the test environment and before merging into the business repository's main and releasing (merging into a main you control or into the personal main branch above does not need it). Where the review gate is `required`, the process convention itself cannot replace the human acceptance; where it is `auto`, loome's own verification is the acceptance. Merging into a shared main and releasing need the user's authorization either way. While waiting for confirmation, merge or release, report the current stage in each case; do not mark the whole chain complete early. Protected-branch permissions on the repository are still enforced as they actually are.

A release must strictly use the branches and CI stages prescribed by the project handbook; do not create a new release branch to get around the existing flow. If staging and production belong to one release pipeline, "release to staging only" means completing that pipeline's staging stage and stopping at the manual production node, not creating a separate staging branch.

## Starting work

1. First read the project's repository registry and the corresponding requirement record, and confirm the requirement source, acceptance conditions, repositories involved and still-open questions. Permissions, branches and environment results are dated snapshots; re-check them per task before executing.
2. Before entering a business repository, read its applicable `AGENTS.md` and check the remote address, current branch, HEAD and existing changes. Keep the user's changes; never reset, clean or pull them into a commit automatically.
3. Before implementing a feature, split or reuse the task platform's tasks per the requirement convention, and record the mapping between tasks and repositories. When only organising documents or doing read-only research, do not create business development tasks just for the process.
4. Work in the isolated worktree for the business repository, recording the absolute path, branch and baseline commit. First check whether a suitable worktree already exists; different requirements do not share one writable worktree.
5. At the start, at stage progress and at wrap-up, read back all the task platform's related tasks (including completed ones), reuse the same task plan and add only what is actually missing; set in-progress only when work actually starts, and complete a task only when its own acceptance conditions are met. Advance the requirement status per the actual workflow and delivery stage; after writing, read back the relations, assignee, description and status; updating only local documents is not enough.
6. After test or staging acceptance passes, write back who confirmed (the person, or the verifying agent under an `auto` review gate), the date, the version, and the scope the user explicitly confirmed, and check task acceptance coverage and the follow-up merge and release items. Without per-item acceptance notes, do not presume all scenarios passed; staging passing is not production done, and does not automatically authorise deployment or closing the requirement.
7. After the production release, write back the release evidence promptly; once production business regression is confirmed, close the requirement through the platform's legitimate path; successful deployment or a static-resource check cannot replace business regression. Before closing, check task coverage, acceptance conclusions and time records, and clear out stale current-state notes; keep historical evidence; read back after writing. The project's concrete status mapping and time-tracking limits are maintained in the project's process documents.

## Complex requirements: development session and progress session (2026-11-19)

**Enabling condition** (either one makes a requirement complex): it involves two or more business repositories; or the development plan has 5 or more development tasks (task-platform tasks plus parallel sub-tasks combined). The numbers are local empirical values. When enabled, two Agent sessions split the work; other requirements follow `<loome>/core/rules/delegation.md` (IS-1..4) for interactive handoff, including every test-found fix. It can be combined with [parallel development](parallel-development.md); the progress session does not replace the main Agent's integration and review.

- **Development session**: does the implementation and maintains the plan and progress in the requirement record (the full record lives there). At the following nodes it pushes one summary to the progress session using the hosting Agent environment's inter-session messaging tool: a batch of commits is done (attach the review conclusion), a round of integration or verification produced a result, a blocker appears or clears, something needs the user's decision. Push nothing when there is no new progress. A summary states, in order: time; done (repository, commits, content, review and test conclusions, new items only); in progress; next step; blockers or items awaiting a user decision.
- **Progress session**: writes no business code. It aggregates the pushes for the user and answers the user's questions about progress. For a question the user answers here, it first checks existing decisions, then relays it to the development session, quoting the user's own words, with authorisation reaching no further than those words. Outward-facing operations such as pushing, opening a merge request, deploying and writing to external systems are not authorised by relaying; the user must confirm directly in the development session, and the progress session only reminds the user to go and confirm. Business decisions answered in the progress session are recorded at once by the progress session per the iteration-record convention of the delivery workflow, with the number and location noted when relaying; the development session cites that record and does not record it again. Decisions the user answers directly in the development session are still recorded by the development session.
- A push is only a summary; it cannot replace the requirement record and is not verification evidence; before relaying, the progress session checks against the requirement record.

## Requirement source and coverage (2026-10-14)

Before drafting a plan, read the task platform's complete requirement description, acceptance conditions and linked test cases; also look at attachments, prototypes and confirmed supplementary notes that affect this scope. Do not start implementing from the requirement title, a chat summary or an old plan alone. Record the source link/ID, the date read, and the update time or version where available; state separately "no linked cases provided" and "cases could not be read"; never invent what was checked.

Maintain a short coverage table in the existing requirement record or plan, covering all requirements and cases in this scope in full; there is no need to copy the task platform verbatim. Keep key conditions, steps and expected results, and point to the original source; equivalent cases may be merged, but keep each ID, and do not merge away differences in role, boundary or result.

| Task platform requirement / case source | Conditions and expected behaviour | Plan / implementation location | Verification layer, mock boundary and result | Status or difference |
|---|---|---|---|---|
| Source link or ID, version / date read | The necessary summary of role, preconditions, key steps and expected result | The matching plan section, repository or code location | Layer (`unit` / `integration-chain` / `e2e` / `agent` (an agent ran the app, browser, device or screenshot comparison and kept the evidence) / `manual` (with the reason an agent cannot)), mock boundary, test ID `<alias>.AC<n>`, and passing `TR-…` alias | Covered, to clarify, unverified, or excluded after confirmation with the basis |

Include `<loome>/core/delivery-workflow/docs/speed-rubric.md` (SP-1..5) in this table. Plan every in-scope page and API, measure during development and integration, then recheck fixes, acceptance and release on the corresponding build. Keep missing measurements visible.

For an automated check, declare the verification layer and mock boundary (`<loome>/core/delivery-workflow/docs/test-coverage-rubric.md`, `TC-1`..`TC-4`, `TA-1`..`TA-9`), name the test ID `<item alias>.AC<n>`, and attach the passing run's `TR-…` alias (`<loome>/core/delivery-workflow/docs/tests.md`). In the plan stage fill in the source, expected behaviour and planned verification; in the implementation stage add implementation and verification evidence; in the review stage re-check the source and differences per the requirement-conformance review standard of the `reviewing-changes` skill. The same table runs through the whole process; do not create three duplicate lists; a simple requirement may use an equivalent item-by-item list.

- When the source requirement differs from a decision made in discussion, record the difference, who confirmed it and on what basis and date, and state which agreement is currently in force and whether it still needs to be written back to the task platform; never silently pick one version.
- When the task platform later adds or changes requirements, first identify the impact on scope, plan and tests, then confirm how to take them in; do not silently expand the scope of this development.
- When the source cannot be accessed, record the missing scope and the version that was verified. Unaffected work may continue; implementation or acceptance conclusions that depend on unconfirmed content must not be marked complete.
- The business spec holds the confirmed behaviour contract and the coverage table links source, implementation and evidence; do not copy task platform attachments or real business data wholesale into the repository.

## Follow the target repository's specs and tests

The requirement record and the plan in the collaboration repository only say what to do this time; the target business repository's own specs, requirement docs and tests are equally a basis for design and development.

- **When designing and developing**: read the existing specs (e.g. `openspec/specs/`, `docs/`), interface contracts and tests in the target repository that relate to this change. When the plan conflicts with the repository's existing conventions, record the difference and confirm it first; do not silently override. Add tests in the repository's existing framework and case style; the repository's existing tests must not gain new failures from this change, and failures already in the baseline are recorded as they are.
- **Common components follow the repository's existing implementation**: for toast, centred dialog, bottom sheet and similar common components, when the design differs from the repository's existing component, keep the existing component and do not make a one-off style; record the difference in the requirement record. See the UI review standard (visual consistency and component reuse) of the `reviewing-changes` skill.
- **Icons use images or icon components, not special characters**: do not substitute Unicode characters for arrows, ticks, crosses and the like; prefer the icons in the design and the project, and when neither has one default to Lucide, recording source and licence in the repository. See the UI review standard (visual consistency and component reuse) of the `reviewing-changes` skill.
- **When writing spec files into the target repository** (e.g. an openspec change, an interface contract doc), after implementation is complete and before submitting the MR re-check them against that repository:
  1. Format, directory and naming against the repository's existing files of the same kind and its spec rules.
  2. Content item by item against the final code, the repository's existing specs and tests, confirming that the description matches the implementation.
  3. Remove content that holds only in the collaboration repository or on this machine, such as local paths, requirement-record references and process discussion (see also the business-spec convention in the previous section).
  4. Where it overlaps or conflicts with existing specs, state the modification or replacement explicitly in the change.

  Record the check result in the requirement record as review evidence.

## Linking commits to the task platform (2026-10-22)

Where the project's task platform requires a source-commit keyword, every commit in a business repository for a work item linked to the platform must carry that item's source-commit keyword verbatim in its commit message.

- Copy the keyword verbatim; do not hand-write, rewrite or truncate it.
- How to obtain it is in the project rules (`paths.project_rules`).
- If it cannot be obtained, stop first and tell the user; do not commit without the keyword.

## Backend database changes (2026-11-19)

When a backend change touches database structure or data (create table, alter table, add index, data correction):

1. **SQL files go into the repository**: in the SQL directory the business repository prescribes, add this version's SQL file; file name, comments and statement style follow the existing files in that directory, and state the change (which tables, why, execution order or dependencies). It is reviewed together with the requirement's commits.
2. **Release with the same SQL**: test-database execution and the production change ticket both use the statements in this file; do not write different ones in the ticket. When the SQL needs adjusting, change the repository file first and then execute per the changed file. A production database change is submitted as a change ticket per project convention, executed after approval, and the result recorded in the requirement record.
3. **Register the version**: in the project's version registry document, write the version number and change, with the version number following the project naming rules; different repositories have different registry documents, so use the one matching the repository.

The SQL directory, version-number rules, registry document and ticket entry are in the project's release handbook (`paths.release_handbook`).

## Environment and integration

- A business repository is a shared repository: when running on this machine, change as little as possible of its existing start commands, package config, application config or deployment config. Prefer an outer launcher, process arguments and config generated outside the repository.
- Verify the toolchain against the current repository's version files, build config and source, and record the actual results. Do not apply another repository's Node, JDK or package-manager version to the current repository.
- A `local` name does not mean an isolated environment. Before starting, check the database, Redis, MQ producers and consumers, scheduled jobs, service registry, and the actual behaviour after remote config overrides.
- Confirm the target addresses of the frontend proxy, gateway and backend RPC. When integrating local code, check that requests really reach the corresponding local process, to avoid having verified only the shared remote version.
- When running several worktrees at once, plan ports, caches, logs and test resources separately. A worktree isolates file changes, not databases, messages, ports or external services.
- Independent tests (unit tests, type checks, lint and compilation that do not depend on local services, ports, databases or proxies) may run on a remote test machine to relieve local resource pressure; tests that depend on local services or integration stay local.
  - Test machines are registered in a locally Git-ignored place (`paths.test_hosts`, default `<state-root>/machine/test-hosts.md`); when none is registered, run locally.
  - For each one record the SSH alias (hostname, account and key live only in `~/.ssh/config`), hardware, the verified toolchain and date, the dedicated working directory and the limits.
  - Sync the current worktree to the test machine's dedicated directory without overwriting any existing checkout on the test machine; choose the toolchain by the current repository's version files and install dependencies by the lock file.
  - The sync method must be safe and need no per-time confirmation (user decision, 2026-11-23): committed content goes by `git bundle`, uncommitted content by a `git diff --binary` patch or an archive, transferred by `scp` to the test machine and fetched or applied in the dedicated directory; never `git push` to the test machine (especially not `-f`), keep temporary files in the scratchpad, and do not clean up with `rm -rf`. When a command in use is not on the no-confirmation list, ask the user first to add it to the user-level allow rules; do not bypass confirmation.
  - Evidence states the test machine's SSH alias, the commit, and whether uncommitted changes were included.
- Environment verification does not call bulk-sync or other business write interfaces. Actual functional verification uses approved test environments and test data, and writes obey the requirement's agreement.
- Writes to a development or test database follow `DD-1`..`DD-4` in [Development and test database writes](#development-and-test-database-writes).
- After finishing a round of development verification or testing on a development or test environment (service or database), restore the data written in this round automatically (user decision, 2026-11-27): once this round's evidence is recorded and neither later steps nor others' review will use that data, start a new subagent to run the restore method from the data-change record and check it, without pausing or stopping the main task; register the restore result back into the same record. The restore scope is the data this round itself wrote or changed, including switches and config opened temporarily for testing. Outside this: data created by others; test accounts and their bindings registered for reuse under the next item; writes marked "keep" in the record (kept at the user's request or left for others to review); table structures created to deploy code and branches deployed for test (dropping a table still asks the user first per the project's DDL rules). When a command used for restoring triggers a permission prompt, explain it in the message as `<loome>/core/rules/shell-commands.md` requires, and the main task continues.
- Test accounts must be registered and reused: a test account (including password) supplied by the user or newly created during verification is written, immediately on obtaining or creating it, into the project's designated Git-ignored file (`paths.test_accounts`, default `<state-root>/test-accounts.md`, mode `0600`), noting purpose, role, organisation and source; afterwards check that file before asking the user. Controlled documents record only the account file's location, never the password.

### Development and test database writes

When: `W` before a write to a development or test database. An environment that shares a production database counts as production.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| `DD-1` | **Missing test data is mocked without asking** (account binding, relations, status, count limits, etc.; user decisions, 2026-11-23 and D-66ca3091): no going through the real business flow, waiting for the next day or asking each time. Create it through an interface, and write SQL only when an interface cannot; prefer adding rows; change existing rows only in the test organisation, recording the original value first. | W | Must-fix |
| `DD-2` | **Additive structure changes run without asking** only when a decided requirement needs them and they are a new table (with its own indexes) or a nullable column without a unique constraint (D-66ca3091, confirmed by the user on 2026-12-11 for exactly these two types). The statement comes from the repository's SQL file (see "Backend database changes"). The session that needs the write runs it; it does not wait for the user to repeat an approval there. This does not override a denied permission prompt (`HITL-7`) or an explicit pause (`HITL-1`). | W | Must-fix |
| `DD-3` | **Everything else asks first:** any other structure change (an index or constraint on an existing table, a NOT NULL column, a changed default, drop, rename, retype), changing existing data outside the test organisation, deleting rows this work did not create, and every production change. Restoring this round's own registered writes follows the restore item under "Environment and integration". | W | Must-fix |
| `DD-4` | **Target confirmed and write registered:** the connection host is the project's registered development or test database, and every write is in the data-change record (`paths.data_changes`; if absent, ask the user once where it goes) with its SQL and a restore statement; running a restore that drops a column or table still asks first. | W | Must-fix |

## Verification and delivery

| State | Minimum evidence to record |
|---|---|
| Toolchain installed | The actual version command and its result |
| Compiles | Command, commit, exit result; state whether tests were skipped |
| Tests executed and passed | Command, actual test count, result; zero tests are not treated as passing. Record runs with `delivery.py test run` and cite the `TR-…` alias (`<loome>/core/delivery-workflow/docs/tests.md`) |
| Process started | Start command, listening address, start result |
| Business flow integration passed | The commit combination across repositories, request targets, scenarios, actual results and what was not covered |
| (1) Functional rendering passed (required when there are pages; blocks submitting for test) | Command, case count, result and screenshot paths of the automated rendering test or smoke run: no "resource load failed" on the page, no console errors, key blocks present; the matching stage-gate evidence is `render` |
| (2) Design consistency (before submitting for test) | Compare the screenshots from (1) against the design nodes and UI chapters registered at the iteration entry, page by page, and classify differences (omission / intentional deviation / design conflict); omissions must be fixed, intentional deviations and conflicts go into the improvement-proposal table; an incomplete comparison does not pass. The matching stage-gate evidence is `design_check` and `proposals` |

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| `DP-11` | **Verification surface matches input (D-42c54d5c):** verify on the surface where the issue, bug report, or requirement was raised or specified (UI/user-visible surface -> real UI verification with proof such as a screenshot path or owner confirmation; API -> real API path; CLI -> real CLI). Lower-layer checks (unit tests, DB/SQL reconciliation, single-API checks, logs) complement but never substitute for input-surface verification, even when the root cause or fix is backend-only, config-only, or a DB/data migration. Never mark verified/fixed, submit for retest, or close without surface-matching proof; record an explicit unverified/blocked gap instead. | Before marking verified, submitting for retest, or closing | Must-fix |

A frontend task (a development-plan item or task card) links the matching node of the tech-design doc's UI chapter through the frontend task card template (`references/frontend-task-card.md` of the `development-workflow` skill), and its acceptance reads "compare against <UI chapter node>"; before advancing a stage run `check_gate.py` (see `references/stages.md` of the `development-workflow` skill) and attach the output to the report; the plan stage's stage-gate evidence `ui_basis` lists each page's design basis, or states the reason when there is no UI. See the UI chapter of the tech-design doc convention of the `development-workflow` skill.

### Deviating from the design and contracts that fall short

When any of the following is met during development, write it into the improvement-proposal table in the tech-design doc's UI chapter with "source" marked "found during development", then keep developing without waiting for the user:

1. Page organisation differs from the PRD or design (including splitting pages or components to reduce coupling);
2. There is no design basis and a style or structure was chosen on one's own;
3. The contract falls short (missing field, field meaning does not match).

The main Agent counts only this table when aggregating; writing "tentative" in a report or code comment is not reporting. When done, present the newly added entries in the table to the user together for a decision.

### Verifying without disturbing the user's computer

For verification that needs the UI, choose in this order, and do not use a later layer if an earlier one can do it:

1. Headless methods: command line, automated tests, headless browser, developer-tool CLI or automation interfaces;
2. Tools that drive one named app without taking the screen (e.g. computer-use `app_*` tools);
3. Full-screen computer use: only when both earlier layers cannot do it, and there is no need to ask the user beforehand.

Before occupying a shared graphical tool (such as WeChat DevTools), obtain the lease first per the project's lease convention.

### Delegating verification tasks to subagents

Complex integration, end-to-end acceptance and similar verification items are split by scenario among subagents (the general rule is the subagent delegation convention the project enables, `<loome>/core/rules/delegation.md`), so the main Agent need not operate each item personally. When delegating:

- Each subagent owns only one group of mutually independent scenarios, and is told the entry, the source of accounts (never write passwords or verification codes in the prompt), the test data, the expected results and the evidence to return (request target, response, screenshot paths).
- Scenarios that change shared state (school configuration, switches, shared devices) are scheduled by the main Agent: only one Agent writes the same shared config or operates the same device at a time; record the original value first, restore and re-check after verification, and keep the window affecting others as short as possible.
- Subagents obey the same permissions and safety boundaries as the main Agent and cannot perform an operation on the main Agent's behalf that has been refused.
- The main Agent aggregates and verifies each subagent's evidence before updating the requirement record; a subagent's report is not verification passed.

A handoff states at least: what was completed, the current branch and worktree, commits or uncommitted changes, the MR link, verification evidence, blocking reasons and next step. A single repository's tests passing cannot directly mark a cross-repository requirement complete.

At handoff also check the task platform's task breakdown, status and actual-time registration. Register by the work-record and daily-allocation rules the project enables, based on actually collected records or facts the user explicitly gives; keep gaps in history that has no basis, and do not estimate personal effort from chat span, waiting time or build duration, and do not auto-fill planned, estimated or remaining hours. Before registering, verify the project's unit, precision, conversion and registration level; query existing records to prevent parent-child duplicates or repeated appends; save the receipt and read back after writing; ask the user for gaps all at once, without blocking progress write-backs that can be completed independently.

## Merging branches locally

Fast-forward a local `main` with `git fetch . <branch>:main` (when `main` is checked out in a worktree, git refuses it: use `git merge --ff-only <branch>` there), not `git push .`. When several branches are merged in a row, merge them all locally first and push `main` once at the end (where pushing `main` is permitted). Tests that need a second repository sync it with `git fetch <path>`, not `git push`. Details: the shell-commands rule, "Git cleanup and experiments".

## Shared development branches

For a development branch that has a remote and is used by several people, and for work branches cut from it. `personal-main sync` and loome's own `self-apply` keep their own rules.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| `DP-5` | **Take in the remote first (rebase):** `git fetch` the target remote branch before the commit and before pushing. If it has new commits, rebase your local unpushed commits onto it (`git rebase --autostash <remote>/<branch>` keeps uncommitted edits), resolve conflicts (`DP-6`), rerun the affected tests, then commit or push. | Before each commit / push | Must-fix |
| `DP-6` | **Keep both intents in a conflict:** read the other side's commits before resolving. If a colleague's change is unclear or the two behaviours contradict each other, ask the user (`decision_conflict`); never drop or overwrite it. | Conflict | Must-fix |
| `DP-7` | **Push promptly, never by force:** once the commit has passed its tests and review, push it promptly to `origin` instead of letting commits pile up (on owner-listed shared branches and own feature/work branches). If the push is rejected or behind, fetch, rebase onto `<remote>/<branch>`, resolve conflicts, retest and push again. Never force-push, rewrite pushed history or lose others' commits. Unfinished work stays on your own work branch. | After each commit | Must-fix |
| `DP-8` | **Push without asking each time only where the user said so:** the user named this branch of this repository as shared by several people, or approved ordinary pushes to it from now on (a recorded decision or the project rules). That covers ordinary pushes to that branch only; approval of a single push covers that push only. `main`/`master`, test-release, release and production branches need their own authorization, also when the shared branch is merged into them; any other shared branch is asked about first. | Before pushing | Must-fix |

## Automatic cleanup of merged worktrees

When a worktree's content has been fully merged into main, delete that worktree and its local branch directly, with no further instruction from the user; this applies at requirement wrap-up and also to leftover worktrees found during an inventory. Before deleting it must pass the two mutually independent checks below; if either fails, keep the scene and report the difference (for child branches of parallel development the integration branch is the reference, see [parallel development](parallel-development.md#cleanup)):

1. **Commit verification**: `git rev-list --count <main>..<branch>` is 0, or the remaining commits are confirmed by `git cherry <main> <branch>` to have their patches already in main; and `git status --porcelain` is empty, with no uncommitted or untracked content.
2. **Content verification**: check item by item the branch's unique changes and uncommitted/untracked files, confirming their content already exists in main or at the current authoritative location (such as the new path after a directory migration, or Git-ignored records under the state root). Squash merges, manual migrations or rewritten content cannot be judged by commit relations alone; where only stale content such as old-path links differs, list it in the report.

To look over many at once, `delivery.py branches plan` lists every local branch and worktree with what keeps it. It is not automatic cleanup. An item is listed only when every commit itself is in a branch that stays, which is stricter than check 1. `branches clean` does no content check: the owner's confirmation of that list takes the place of check 2 (skill `controlling-flows`, CF-13).

After passing, delete: for an app-managed worktree prefer the host's archive or cleanup tool; for a manual Git worktree use `git worktree remove <path>` and `git branch -d <branch>` without `--force`, so git itself refuses a dirty worktree or an unmerged branch; never delete the directory directly. A branch merged as rebased, cherry-picked or squashed commits is refused by `-d`: once checks 1 and 2 above have passed, delete it with `git branch -D <branch>` as its own command, never as the first attempt. Pinned or running sessions, other requirements' worktrees, remote branches and release branches are outside automatic cleanup. Report the deleted items, the basis of the two checks, and the items kept.

## Repository wrap-up after the requirement is done

This is the default action after every requirement is done, carried out on the confirmed delivery scope without the user repeating the wrap-up instruction; it does not permit merging, releasing or closing early a requirement whose acceptance conditions are not yet met.

1. Check this requirement's checkouts, branches, worktrees, and uncommitted and untracked content. Merge the collaboration repository's changes into main per project convention; after a directory migration, first move the valid rules and records to the current authoritative location, without restoring retired structure or overwriting newer conclusions.
2. After a business repository's feature is delivered through the prescribed MR flow, only switch back to its existing main checkout and `pull --ff-only` the remote; do not merge the delivered requirement branch locally again (merging child branches into the integration branch during development is not limited by this). When main is occupied by another worktree, go into that checkout; with unsaved changes, divergence or a failed pull, keep the scene and report, with no reset or forced switch.
3. Check that main and the remote agree and the working tree is clean; when the collaboration repository has no remote, record that as it is. Verify the collaboration repository's newly merged result according to the scope of change.
4. Per [Automatic cleanup of merged worktrees](#automatic-cleanup-of-merged-worktrees), delete the local development branches and worktrees of this requirement that were delivered and passed both checks. Save necessary material and local config first; with uncommitted content, migrate or keep it properly first and never discard it automatically. Remote branches, release branches and other requirements are outside default cleanup.
5. App-managed worktrees use the host's archive tool; when protection such as a pinned task blocks archiving, do not bypass it, keep the branch and record the condition for later cleanup. The final report states the merged commits, main/remote consistency per repository, verification results, cleaned items and kept items; unfinished cleanup does not change a business delivery status that has already been proven.

## Release and post-deploy tracking

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| `DP-10` | When a diff introduces (1) new external domains / outbound hosts, (2) new environment variables or secret keys, (3) new async telemetry / reporting pipelines, (4) cutover DML / data migration scripts, or (5) temporary tables or code paths needing delayed cleanup, classify each item using the hard split rule: if it needs independent scheduling, an external reply, a separate release, or crosses release day, create an independent `work_item` (`blocks_release`, `depends_on` + `blocks_completion`, or `depends_on` + `derived_from` + `unblock_delay`); otherwise declare it in `release-checks.json` (`when: pre_release` or `post_deploy`, `mode: block` or `warn`, with read-only `verify`) via `delivery.py gate checks add`. `blocks_completion` warns on `released` and blocks `completed` until closed. | Any change introducing release or post-deploy follow-ups | Must-fix |

## Records and sensitive information

- Documents never store passwords, tokens, private keys, cookies, full authentication config or real user data. Record only necessary config item names, controlled file locations and redacted results.
- Distinguish source facts, runtime evidence, inference and items to confirm. Record dates, repository commits and sources; a permission failure does not directly imply the project does not exist, and a build authentication failure is not a Git permission failure.
- New conclusions update the current summary and append date, evidence and decision in the requirement document. Superseded conclusions are marked explicitly, so an Agent cannot misread the current state from a historical paragraph.
