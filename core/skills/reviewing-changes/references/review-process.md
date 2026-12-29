# Dimension-by-dimension review process

Updated: 2026-11-30. Applies to code review and pre-commit self-check. **Before committing, every relevant review document must have been reviewed once by an independent review Agent, and the must-fix items must be cleared to zero before the change is committed or merged.** Review standards are split into several review documents by evidence source; each review Agent reads only one, which limits the number of rules a single Agent must follow at once; candidate issues are then verified independently one by one to reduce false positives.

## Sources

| Source | What was adopted |
|---|---|
| [Anthropic Claude Code `code-review` plugin](https://github.com/anthropics/claude-code/tree/main/plugins/code-review) | Parallel multi-Agent review, reviewing only this change, each candidate issue verified by an independent Agent, a false-positive exclusion list, reporting only what can be confirmed; models of different tiers by task difficulty |
| [Anthropic Claude Code `pr-review-toolkit` plugin](https://github.com/anthropics/claude-code/tree/main/plugins/pr-review-toolkit) | Specialized Agents split by concern, triggered by change type, re-check by the original Agent after fixes |
| [IFScale: How Many Instructions Can LLMs Follow at Once?](https://arxiv.org/abs/2507.11538) | The clause-count limit per review document, see [Organization and clause-count limit](dimensions/index.md#organization-and-clause-count-limit) |
| [Google Engineering Practices: What to look for in a code review](https://google.github.io/eng-practices/review/reviewer/looking-for.html) | Basis of the check dimensions: functionality, complexity, tests, naming, comments, consistency |
| [GitHub: About comparing branches in pull requests](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/proposing-changes-to-your-work-with-pull-requests/about-comparing-branches-in-pull-requests) | Default review scope: three-dot comparison starting at the merge base, looking only at changes introduced by the branch itself |
| [Conventional Comments](https://conventionalcomments.org/) | Blocking and non-blocking levels |
| [CodeRabbit](https://docs.coderabbit.ai/overview/architecture), [PR-Agent compression strategy](https://github.com/qodo-ai/pr-agent/blob/main/docs/docs/core-abilities/compression_strategy.md) | Cost control: use models in tiers for context gathering vs deep reasoning; prepare the review context in advance |
| [Anthropic Prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) | Cost control: a cache of a shared prefix can be reused only after the first request starts returning |
| Local additions | Document grouping and trigger conditions, tool-independent dispatch and degradation, general requirements derived from the 2026-10-16 trial run |

## Default review scope

By default, review only **what the current branch adds relative to the target branch**, with no repo-wide scan:

- The comparison starts at the merge base of the current branch and the target branch (`git merge-base <target branch> HEAD`), consistent with the three-dot comparison an MR/PR page shows by default; the target branch is the MR's target branch, or the repository default branch when there is no MR.
- The scope includes all commits after that starting point, plus uncommitted changes and untracked files in the working tree.
- When the caller or user explicitly specifies another scope (a commit, a commit range, an MR), review that scope.
- Review Agents may read code outside the scope to understand context, but raise issues only for changes inside the scope; pre-existing problems outside the scope are listed only as out-of-scope findings.
- The conclusion states the actual scope: repository, target branch, merge base, HEAD, whether uncommitted changes are included.

## Steps

1. **Prepare the context pack** (main Agent): determine the review scope per the section above and assemble one context pack shared by all review Agents:
   - Scope: repository path, the command to get the diff, the list of changed files with line statistics;
   - Summary of the requirement and acceptance criteria, the scope declaration (if any), and the original paths;
   - `ui_basis` (required): the design basis for each page the change touches: the design node registered in the iteration entry (including an Agent first draft), the UI chapter node of the tech design, and the path of the improvement proposal table; for changes with no UI, write "none" and the reason. A context pack lacking `ui_basis` cannot start review;
   - The `AGENTS.md` and specialized standards paths applicable to the repositories the change touches, and, for cross-repository calls, the other repository and branch;
   - Derived checks and scoped decisions (when `delivery.py pipeline status` shows `review_selection != off`): run `delivery.py checks select --repo <repo> --diff <base>` (or read the external review tool's output when `provider: "external"`, PS-5) and include the selected active checks, their reasons, and scoped decisions. When `review_selection` is `off`, skip silently and say nothing about it (PS-1).

   The context pack is a starting point for investigation, not a boundary: review Agents must still open the source themselves to confirm.
2. **Select review documents**: decide, document by document using the table below, whether each is enabled, recording "enabled / not enabled" and the reason; when unsure, enable.
3. **Review in parallel**: dispatch one independent review Agent per enabled review document (not the Agent that wrote the code), giving it only: the context pack, one review document, and the "General requirements for review Agents" below. Do not give several review documents to the same Agent, and small changes are no exception; a small change just enables fewer documents.
4. **Verify one by one**: give each candidate issue to one independent verification Agent. A verification Agent does not need the full context of the main Agent or the review Agent; give it only:
   - The issue description, location, trigger condition and the evidence the review Agent gave;
   - The original text of the cited clause (only that clause and its related judgement points, not the whole document);
   - The review scope (repository, the command to get the diff), and the paths of the basis files needed to confirm.

   Do not give it other candidate issues, other review documents or the main Agent's conversation. The verification Agent confirms that the issue really exists, the clause really applies, it lies within this change, and the fix suggestion is feasible; issues that cannot be confirmed are deleted, or marked pending verification with the missing evidence stated.
5. **Summarize**: the main Agent de-duplicates, merges issues at the same location, unifies levels, and outputs per the conclusion format in [General standards](standards.md#review-conclusion); code issues, delivery to-dos and out-of-scope findings are listed separately. Triage every `pending-verification` item under `<loome>/core/rules/asking-the-user.md` (`HITL-2`, `HITL-9`): escalate to HITL only if the missing evidence itself triggers a hard gate; otherwise keep it in verification limits or apply the `EB-1`/reversible default with a brief opt-out note. Beside the Markdown conclusion, write the structured findings JSONL file (`<review>.findings.jsonl` or `findings.jsonl`, rubric RF-1 to RF-4 in [General standards](standards.md#structured-findings-jsonl)) with one line per confirmed finding (`id`, `location`, `level`, `fixed_here`, `reusable`).
6. **Re-check**: after fixes, the Agent corresponding to the review document that raised the issue re-checks the relevant items and updates `fixed_here` (and `reason` / `waived_by` for unfixed findings with a stated rationale or waiver decision) in the structured findings file. When `review_selection != off`, run `delivery.py checks record --from <findings.jsonl>` (plus `--check <ref> --outcome passed` for selected checks with no findings, and `--evidence <gate-evidence.json>` when applicable) to update check `hit`/`acted`/`ignored` counts and persist results for pre-merge verification.

### Derived check selection and recording (RS-1 .. RS-4)

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| RS-1 | When `review_selection` is `off`, no selection or recording runs and nothing about derived checks appears in review output (PS-1) | R | Must-fix |
| RS-2 | When `review_selection != off` and `provider != external`, `delivery.py checks select --repo <repo> --diff <base>` ran and its selected active checks and scoped decisions are included in the context pack | R | Must-fix |
| RS-3 | When `review_selection` has `provider: "external"`, the external output is read/imported via `delivery.py checks record --from <jsonl>` without re-running loome selection (PS-5) | R | Must-fix |
| RS-4 | After confirmation and re-check (when `review_selection != off`), `delivery.py checks record --from <findings.jsonl>` (plus `--check <ref> --outcome passed --proof <evidence> --repo <repo>` for selected agent-verified checks with zero findings, never for `verify: manual` ones, and `--evidence <gate-evidence.json>` when applicable) updated behavioral counts (`hit`/`acted`/`ignored`) and recorded verdicts for selected checks | R | Must-fix |

### Decision-by-decision review before committing (DR-1 .. DR-4)

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| DR-1 | Before the commit, the in-force decisions relevant to the change were collected: `delivery.py decisions <iteration> --path <repo>:<path>` for each changed file, plus the scoped decisions of `delivery.py checks select` when `review_selection != off`; superseded, rejected and proposed ones are excluded | Before committing code | Must-fix |
| DR-2 | The review output has one line per collected decision, by `full_number`, `number` or alias, with a verdict: obeyed, broken (with `file:line`), or not applicable (with a reason); no decision is covered only by a group verdict | Before committing code | Must-fix |
| DR-3 | No decision is broken: each broken one is fixed in the diff, or the user has first changed or superseded the decision and the record is updated; the agent never waives a decision itself | Before committing code | Must-fix |
| DR-4 | Two collected decisions that contradict each other are reported to the user as pending verification, not resolved by the agent | Before committing code | Must-fix |

### Pass conditions

- Every enabled review document has a clause-by-clause conclusion from an independent review Agent, and candidate issues have been verified one by one.
- All **must-fix** code issues are fixed and have passed re-check.
- **Suggestion** items are fixed, or the reason for not fixing is stated in the conclusion.
- **Pending verification** items are listed in the conclusion (verification limits) with the missing evidence and triaged by the main Agent against `<loome>/core/rules/asking-the-user.md` (`HITL-2`, `HITL-9`): escalate to HITL only when the missing point itself hits a genuine hard HITL gate (unresolved product/requirement or architecture conflict `EB-3`, recorded decision conflict `DR-4`/`DV-11`, conflicting finalized docs, or irreversible/external/security risk). Routine unverified details, `EB-1` preserved-behavior checks, convention-aligned placement, or reversible rare-data edge cases never escalate or piggyback onto an unrelated HITL gate — keep them in verification limits or apply the safe default and disclose it as an opt-out line.
- **Delivery to-dos** do not block this commit, but must be done before the corresponding test deployment, merge or release milestone.

### When review Agents cannot be dispatched

When the tool does not support subagents, or the current Agent is itself a subagent and cannot dispatch further, do not substitute a self-review for independent review: mark "review incomplete", list the documents awaiting review and the context pack, and hand it back to the upper-level main Agent or the user to start the review. Do not commit or merge until the review is complete.

### Whole-branch cross-review before pushing or opening an MR (2026-11-20)

Dimension-by-dimension review proceeds in batches; before pushing or opening an MR, do one more whole-branch review for each repository to be pushed, covering all changes from the target branch's merge base to HEAD. Cross-check with a method different from the dimension-by-dimension review, for example the code-review command built into the Agent tool (Claude Code uses `/code-review high <branch>`). For repositories with high risk or changes that are hard to roll back after release, the user may separately start a deeper review (such as `/code-review ultra`, which must be triggered by the user personally and is billed per use).

- Issues reported by the cross-review are verified one by one per step 4 above before being levelled, not fixed straight off the list; after fixes, re-check per step 6, and state the scope and result of the cross-review in this conclusion.
- Must-fix items must be cleared to zero before pushing or opening an MR.
- When it cannot be run, mark "cross-review incomplete" and leave it to the user to decide; do not substitute the conclusion of the dimension-by-dimension review.

## Review documents and trigger conditions

| Review document | Main evidence | When enabled | Suggested model tier |
|---|---|---|---|
| [dimensions/hygiene.md](dimensions/hygiene.md) Change hygiene | diff, scope declaration | Always | Mid tier |
| [dimensions/behavior.md](dimensions/behavior.md) Behavior | Upstream and caller source, interface contracts | When the change contains code | Strongest |
| [dimensions/consistency.md](dimensions/consistency.md) Consistency and reuse | Similar implementations repo-wide, written conventions | When adding classes, functions, components, styles or wrappers, or calling existing repository capabilities | Strongest (in the 2026-10-16 experiment, a mid-tier model twice let written-convention violations pass on the grounds of pre-existing counter-examples) |
| [dimensions/verification.md](dimensions/verification.md) Tests and delivery evidence | Test code, requirement sources and records, recorded decisions (`delivery.py decisions`, DV-11), build artifacts | When adding or modifying features or tests, when the change implements a work item with recorded decisions, or when the change involves cross-repository, configuration, environment or database changes | Mid tier |
| [dimensions/harness-architecture.md](dimensions/harness-architecture.md) Harness architecture (HA) | Diff, touched pipeline code, existing extension points, plugin-contract decisions | When the change touches harness code or declaration files in the loome repository (`core/`, `adapters/`, `install/`, `profiles/`, `practices/`) or in a bot harness built on loome; not for pure prose or rubric edits | Strongest |
| `<loome>/core/delivery-workflow/docs/speed-rubric.md` Page and API speed (SP) | Scope, budgets, raw samples, traces and comparable retests | Page or API work, performance feedback or changes to their verification rules | Mid tier |
| `<loome>/core/delivery-workflow/docs/test-rubric.md` Tests as the definition of done (TD) | The item's acceptance criteria, `delivery.py test status` output, `testrun` records, test code | When the change implements or fixes a work item (feature, task or bug) | Mid tier |
| `<loome>/core/delivery-workflow/docs/test-coverage-rubric.md` Test coverage, chain fidelity and authoring completeness (TC, TA) | Diff, changed production code, test code, coverage table (layers & mock boundaries), repo `risk` tags | When the change adds or modifies features, bugfixes, business logic, tests or harness rules/skills | Mid tier |
| [frontend/code.md](frontend/code.md) Frontend code quality, solution design and performance | Frontend source | Frontend code | Mid tier |
| [frontend/conventions.md](frontend/conventions.md) Frontend code conventions and component format | Frontend source, component structure | Frontend code | Mid tier |
| [ui.md](ui.md) UI | Pages, components and styles; the places a field is displayed repo-wide, interfaces and test data; new UI copy; real-UI proof for UI-raised issues | UI display, or any input issue, bug report, or requirement raised on or specifying a UI/user-visible surface (even when fixed in backend, config, or DB/data migration; D-42c54d5c) | Mid tier |
| [design-comparison.md](design-comparison.md) Pixel comparison against designs | Figma node exports, page screenshots under the same conditions, diff images | Enabled automatically when the change contains frontend page files (pages, routes, page-level components and styles): pages with a design are compared page by page and conflicts with functionality are raised; C-end pages without a design are written into the requirement record; an incomplete comparison does not pass | Mid tier (needs Figma and browser or simulator tools) |

Model tiers: strongest means abstract tier `l` (default `l:high`, resolved per host via `adapters/<host>/model-tiers.json` and overrides); mid tier means abstract tier `m` (default `m:high` for reviews or `m:medium` for routine checks). Verification Agents default to the mid tier (`m`); when verifying "must-fix" items or when reviews disagree, they may be raised to the strongest (`l`).

When adding or adjusting review documents, obey the [Organization and clause-count limit](dimensions/index.md#organization-and-clause-count-limit).

## General requirements for review Agents

Sent down with every review document:

- Review only code introduced or modified by this change; pre-existing problems are not issues of this change and may be appended at the end as out-of-scope findings.
- Give a conclusion for **every clause** in the document: issue / no issue / not applicable (one sentence of reasoning each), so that no clause is skipped.
- Each issue states: location (file:line), cited clause ID, trigger condition, impact, fix suggestion, type (code issue / delivery to-do), level.
- Conclusions must be based on opened source, dependency docs or run results, with no speculation about code that was not read. Where external context is needed to judge, state what is missing and mark it pending verification (triaged under `<loome>/core/rules/asking-the-user.md` `HITL-2`/`HITL-9` rather than escalating automatically to HITL).
- When rules conflict, the business repository's rules prevail, noted in the conclusion; when requirement documents conflict, the latest finalized one prevails, with the basis listed; when finalized requirement documents genuinely conflict and cannot be judged, mark it pending verification and treat the conflict as a hard HITL gate.
- Do not report: code that looks wrong but is actually correct; issues a linter or formatter would find; nitpicks; code explicitly ignored with a stated reason; problems outside this document (a one-line note of which document should check it is fine).
- When no issue is found, say so directly; do not raise opinions to fill a quota.
- Levels: **must-fix** (blocks merge) / **suggestion** (does not block) / **pending verification** (missing evidence noted in verification limits; escalates to HITL only when hitting a hard gate per `HITL-2`/`HITL-9`). A review document gives a default level, which may be adjusted by actual impact with the reason stated.

## Cost control

The following practices do not change review coverage and are adopted together at dispatch:

- **Merge documents by evidence**: one review document per Agent; documents are merged by evidence source and bound by the clause-count limit.
- **Model tiers**: dispatch by the suggested model tier in the table above.
- **Lean Agent configuration**: review and verification Agents only need to read files, search and run read-only commands; prefer read-only Agent types with the fewest tools, to reduce the tool definitions and rules loaded when each Agent starts.
- **Reuse prompt caching**: when the tool supports prompt caching, start one review Agent first and start the others in parallel once it begins returning, so the shared prefix hits the cache.
- **Record consumption**: attach each Agent's token consumption, or the total, to the conclusion, to help spot anomalies.
