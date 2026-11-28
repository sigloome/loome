---
name: reviewing-changes
description: Use when reviewing code or a merge request, self-checking changes before submitting, or when the change touches frontend code, UI layout, dialogs, pages with Figma designs or code comments.
metadata:
  loome-kind: loome
  source: workspace modules/review-handbook @ 037ffd8
---

# Reviewing changes

Review by dimension following [references/review-process.md](references/review-process.md); read it before starting. Before committing, every relevant review document must have been reviewed by an independent review Agent, and the must-fix items must be cleared to zero before the change is committed or merged.

Project configuration: `.loome/config/project.json` in the project repo, key `paths.<name>` (relative to the repo root unless absolute). `paths.project_rules` is the project's own rules doc (project-specific conventions, no default); `paths.release_handbook` covers release branches, environments, CI, SQL directory, version registry and change tickets.

1. Prepare the context pack (`requirements` must include `ui_basis`: for each page, the design node, the UI chapter node of the tech design, and the path of the improvement proposal table; with no UI, write "none" and the reason). The review scope defaults to what the current branch adds since the merge base with the target branch (including uncommitted changes), with no repo-wide scan; if another scope is specified, use that. Also include the requirement and acceptance criteria, the scope declaration (if any), and the paths of the business repository's applicable `AGENTS.md` and specialized standards (and the project rules at `paths.project_rules`, when configured).
2. Use the trigger table in the process to decide, document by document, whether each review document is enabled, and record the reason ([references/dimensions/](references/dimensions/index.md), [frontend](references/frontend/index.md), [UI](references/ui.md)); change hygiene is always enabled.
3. Dispatch one independent review Agent per enabled review document, at the suggested model tier, giving it only the context pack, that document and the "General requirements for review Agents" from the process; small changes are dispatched too. When dispatching is impossible, do not substitute a self-review: mark "review incomplete" and hand it back to the upper-level main Agent or the user.
4. Each candidate issue is confirmed by one independent verification Agent, given only the issue, the evidence, the original text of the cited clause and the review scope, not the full context; issues that cannot be confirmed are deleted or marked pending verification.
5. When the change contains frontend page files (pages, routes, page-level components and styles), the design comparison dimension is enabled automatically: pages with a Figma design get a page-by-page pixel comparison, and places where the design conflicts with functionality are raised; C-end pages without a design are written into the requirement record. An incomplete comparison does not pass; deliberate deviations and conflicts go into the improvement proposal table, and every "tentative" item in the report must be checked to be in the table. See [references/design-comparison.md](references/design-comparison.md).
6. Before pushing or opening an MR, each repository to be pushed gets one more cross-review of the whole branch (e.g. Claude Code `/code-review high <branch>`); issues it reports are verified one by one as well, and must-fix items must be cleared to zero before pushing; see "Whole-branch cross-review before pushing or opening an MR" in the process.

The conclusion lists: the review scope (repository, target branch, merge base, HEAD, whether uncommitted changes are included), which review documents were enabled, the basis, the issues (location, clause ID, trigger condition, impact, fix suggestion, type, level), delivery to-dos, verification limits, and token consumption. Without evidence, never write "Review passed". The conclusion for a specific requirement is written into its requirement record and linked to the commit or MR.
