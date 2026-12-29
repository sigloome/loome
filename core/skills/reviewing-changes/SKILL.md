---
name: reviewing-changes
description: Use when reviewing code or a merge request, self-checking changes before submitting, or when the change touches frontend code, UI layout, dialogs, pages with Figma designs or code comments.
metadata:
  loome-kind: loome
  source: workspace modules/review-handbook @ 037ffd8
---

# Reviewing changes

Review by dimension following [references/review-process.md](references/review-process.md); read it before starting. Before committing, every relevant review document must have been reviewed by an independent review Agent, and the must-fix items must be cleared to zero before the change is committed or merged.

Project configuration: `.loome/config/project.json` in the project repo, key `paths.<name>` (relative to the repo root unless absolute). `paths.project_rules` is the project's own rules doc (project-specific conventions; default `.loome/config/rules.md` when unset and the file exists); `paths.review_guide` is the optional concise project review guide (default `.loome/config/review-guide.md`, kept weekly per [references/review-guide.md](references/review-guide.md)); `paths.release_handbook` covers release branches, environments, CI, SQL directory, version registry and change tickets.

1. Prepare the context pack (`requirements` must include `ui_basis`: for each page, the design node, the UI chapter node of the tech design, and the path of the improvement proposal table; with no UI, write "none" and the reason). The review scope defaults to what the current branch adds since the merge base with the target branch (including uncommitted changes), with no repo-wide scan; if another scope is specified, use that. Also include the requirement and acceptance criteria, the scope declaration (if any), and the paths of the business repository's applicable `AGENTS.md` and specialized standards (and the project rules at `paths.project_rules` and the review guide at `paths.review_guide`, each when the file exists). When `delivery.py pipeline status` shows `review_selection != off` (skip silently when `off`, PS-1), run `delivery.py checks select --repo <repo> --diff <base>` (or read the external tool's output when `provider: "external"`, PS-5) and include the selected active derived checks and scoped decisions in the context pack. A selected rubric check with `verify: agent` (default) is checked by a review agent, running the app, browser or device when needed; its passing verdict carries `--proof` (screenshot or log path, `TR-…`, URL). One with `verify: manual` is left to a person's verdict, recorded with `--approval-words`.
2. Use the trigger table in the process to decide, document by document, whether each review document is enabled, and record the reason ([references/dimensions/](references/dimensions/index.md), [frontend](references/frontend/index.md), [UI](references/ui.md)); change hygiene is always enabled.
3. Dispatch one independent review Agent per enabled review document, at the suggested model tier, giving it only the context pack, that document and the "General requirements for review Agents" from the process; small changes are dispatched too. When dispatching is impossible, do not substitute a self-review: mark "review incomplete" and hand it back to the upper-level main Agent or the user. The reviewer's host follows RH-1.
4. Each candidate issue is confirmed by one independent verification Agent, given only the issue, the evidence, the original text of the cited clause and the review scope, not the full context; issues that cannot be confirmed are deleted or marked pending verification. Never forward `pending-verification` items straight to the user as HITL questions: the main Agent triages them against `<loome>/core/rules/asking-the-user.md` (`HITL-2`, `HITL-9`) so only genuine hard HITL gates ask for confirmation.
5. When the change contains frontend page files (pages, routes, page-level components and styles), the design comparison dimension is enabled automatically: pages with a Figma design get a page-by-page pixel comparison, and places where the design conflicts with functionality are raised; C-end pages without a design are written into the requirement record. An incomplete comparison does not pass; deliberate deviations and conflicts go into the improvement proposal table, and every "tentative" item in the report must be checked to be in the table. See [references/design-comparison.md](references/design-comparison.md).
6. Before pushing or opening an MR, each repository to be pushed gets one more cross-review of the whole branch (e.g. Claude Code `/code-review high <branch>`); issues it reports are verified one by one as well, and must-fix items must be cleared to zero before pushing; see "Whole-branch cross-review before pushing or opening an MR" in the process.

The conclusion lists: the review scope (repository, target branch, merge base, HEAD, whether uncommitted changes are included), which review documents were enabled, the basis, the issues (location, clause ID, trigger condition, impact, fix suggestion, type, level), delivery to-dos, verification limits (recording non-gate `pending-verification` items without escalating them to HITL), and token consumption. Beside the Markdown conclusion, write a structured findings JSONL file (`<review>.findings.jsonl` or `findings.jsonl`, rubric RF-1 to RF-4 in [references/standards.md](references/standards.md)) with one JSON line per confirmed finding (`id`, `location`, `level`, `fixed_here`, `reusable`). After review confirmation and re-check, when `review_selection != off`, run `delivery.py checks record --from <findings.jsonl>` (and record passing verdicts for selected checks with no findings, with `--evidence <gate-evidence.json>` when applicable) to update check `hit`/`acted`/`ignored` counts. Without evidence, never write "Review passed". The conclusion for a specific requirement is written into its requirement record and linked to the commit or MR.

The project review guide is regenerated weekly under [references/review-guide.md](references/review-guide.md) (RG-1 to RG-7).

## Derived check selection and recording

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| RS-1 | When `review_selection` is `off` in `delivery.py pipeline status`, derived check selection is skipped with no mention in output (PS-1) | R | Must-fix |
| RS-2 | When `review_selection != off` and `provider != external`, `delivery.py checks select --repo <repo> --diff <base>` ran and its selected active checks and scoped decisions are in the review context pack | R | Must-fix |
| RS-3 | When `review_selection` uses `provider: "external"`, the external tool's output is read rather than re-running selection (PS-5) | R | Must-fix |
| RS-4 | When `review_selection != off`, `delivery.py checks record --from <findings.jsonl>` (plus `--check <ref> --outcome passed --proof <evidence> --repo <repo>` for selected agent-verified checks with zero findings, never for `verify: manual` ones, and `--evidence <gate-evidence.json>` when applicable) ran after confirmation/re-check so check `hit`/`acted`/`ignored` counts and gate-evidence results are updated | R | Must-fix |

## Decision review before committing

Before every commit of code, review the diff against each relevant in-force decision separately and list one verdict per decision (rubric DR-1 to DR-4 in [references/review-process.md](references/review-process.md)); a broken decision is must-fix, and only the user changes a decision.

## Reviewer host

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| RH-1 | When `delivery.py quota pick --task-type review --impl-host <host that wrote the change>` returns a pool on a different host than the current session (only possible when the person enabled `delivery.scheduling.cross_host_review` or `balancing`), each review Agent runs there through `delivery.py run start --task-type review --impl-host <host> --pool <pool> --cwd <worktree> --prompt-file <brief> --out <findings file>` and the review is read from that file only when the result says `started: true` and the run ended `ready` (a missing file or another status means the review did not finish: rerun it or fall back to the current host); otherwise review Agents are dispatched in the current host as usual. A pick with no pool (quota exhausted) falls back to the current host and the conclusion says so | R | Must-fix |

## UI verification

Every change that affects what a person sees, and every issue, bug report, or requirement raised on or specifying a UI/user-visible surface, is verified in the real surface before review passes (loome decisions D-e0db09d7, D-42c54d5c).

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| UV-1 | When the change affects anything a person sees (web, app or mini-program pages and components, styles or on-screen copy, chat bot messages and cards, emails, notifications), or when the input issue, bug report, or requirement was raised on or specifies a UI/user-visible surface (even if the root cause or fix is backend-only, config-only, or a DB/data migration), it was rendered and verified in the real surface after its last relevant edit (browser, device or simulator, or one test message to the owner) and the conclusion carries the proof: a screenshot path, or the owner's confirmation in their own words. Lower-layer checks (unit tests, DB/SQL queries, single-API checks, logs) complement but never substitute for real-UI proof. Without proof the conclusion says "UI not verified" and does not pass | R | Must-fix |
| UV-2 | The verification covers each changed state a person can see (for example empty, long content, error, each message variant), or the conclusion names the states left unchecked | R | Suggestion |
