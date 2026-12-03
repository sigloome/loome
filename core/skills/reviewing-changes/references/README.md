# Review handbook

Code review and development self-check standards: a dimension-by-dimension review process, review documents organized by evidence source, general standards, frontend standards and UI standards.

| Path | Description |
|---|---|
| [review-process.md](review-process.md) | Dimension-by-dimension review process: default review scope, context pack, review-document trigger table, multi-Agent dispatch and per-issue verification, whole-branch cross-review before pushing or opening an MR, general requirements for review Agents, cost control |
| [dimensions/](dimensions/index.md) | Review documents: change hygiene, behavior, consistency and reuse, tests and delivery evidence; numbering rules and clause-count limits |
| [standards.md](standards.md) | General standards, source status, code comments in English, requirement source re-check, response data masking, index of development-process check items, how to write review conclusions |
| [frontend/](frontend/index.md) | Frontend review standard (compiled from a team frontend review doc), organized into two review documents: code quality and solution design, code conventions and component format |
| [ui.md](ui.md) | UI review: dialog layout and height, visual consistency and component reuse, async feedback, empty-result confirmation, display format of the same field, page data sources, explanatory text stays out of the UI |
| [design-comparison.md](design-comparison.md) | Pixel comparison against designs: for pages with Figma designs, export page by page, take screenshots, generate diff images and classify them, and raise conflicts with functionality; for C-end pages lacking a design, write that into the requirement record |
| [review-guide.md](review-guide.md) | Weekly scheduled run that regenerates the concise project review guide (`paths.review_guide`): inputs, what passes, how it is committed |
| `../SKILL.md` | Triggered on review or self-check; selects dimensions per the dimension-by-dimension process and dispatches |

When adding or splitting review documents, obey the clause-count limit and update the index they live in and the trigger table of the review process; for other categories, add a file here and update this table and the skill. Review results for a specific requirement go into the requirement record, not into this skill.
