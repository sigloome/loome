# Frontend review standard

Updated and checked: 2026-10-12; on 2026-10-16 organized by chapter into two documents that can be issued separately to review Agents (each within the clause-count limit). Applies to frontend code review, and must be followed together with the [general review standard](../standards.md) and business repository conventions.

Source: compiled from a team frontend review doc (the original citation is recorded in the project configuration); the page showed a last-edited date of 2025-10-22. The documents below fully compile the original clauses and component-format examples, with unified heading numbers, keeping the degree of optional items and suggestions; the example comments are translated to English per the added requirement that code comments be in English.

## CR time points

- Before submitting a requirement for testing: focus on whether it is implemented per the plan and on the impact scope on existing logic.
- Before a requirement goes live.
- Before submitting a bug fix for testing (optional): assessed by the developer. When it is unlikely to be sent back, it can be submitted directly; when unsure, do CR first and then submit, to reduce testing work.
- Before a bug fix goes live.

## Pre-CR checks

- Whether the MR message is reasonable.
- Whether a task-platform link is attached; when there is no link, provide a specific change description. When the purpose of the change is not obvious, add background or reasons.
- Confirm the number of commits in this CR and whether all of them belong to this change, to avoid merging the wrong branch.

## Review dimensions

For frontend changes, dispatch one review Agent for each of the following documents (see the [dimension-by-dimension review process](../review-process.md) for the flow):

- [code.md](code.md): 1 code quality (correctness, simplicity, readability), 2 solution design (component design, state management, code organization), 3 performance optimization (rendering, resources, network).
- [conventions.md](conventions.md): 4 code conventions (naming, code style, comments), 5 component format style suggestions and example.
