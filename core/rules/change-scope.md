# Change scope and simplicity

Source: workspace `modules/dev-handbook/docs/change-scope.md` (updated 2026-11-25) and the root `AGENTS.md` "改动范围" rule. Applies to code, docs and configuration changes made with an agent: make only the changes the requirement needs, and avoid sprawl and over-design. When a business repo has more specific conventions, follow those as well.

Short form: make only the changes the requirement needs and their direct knock-on changes. Do not modify third-party dependency source or its patches on your own; when it seems needed, explain first and get the user's consent. Do not refactor, reformat or "improve" unrelated code along the way, and do not add abstractions, configuration, fallbacks or new files for hypothetical needs. Record out-of-scope findings; do not fix them. Declare the scope before cross-file changes. Behaviour the requirement and recorded decisions do not address keeps its existing behaviour, and a new design looks for existing logic first and reuses it (`EB-1`..`EB-4`).

## Sources

| Source | What was adopted |
|---|---|
| [Anthropic, Prompting best practices: Overeagerness](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices) | Coding rules 1–4 (scope, comments, defensive coding, abstraction), paraphrased |
| [Karpathy-inspired CLAUDE.md](https://github.com/forrestchang/andrej-karpathy-skills/blob/main/CLAUDE.md) | Coding rules 5–7 (surgical changes, think first, verifiable goals) |
| Claude Code community practice ([codersera](https://codersera.com/blog/how-to-stop-claude-code-over-engineering-2026/), [proxify](https://agentic.proxify.io/reference/common-pitfalls)) | Catch scope problems in the planning stage before implementing; one task does one bounded thing |
| Local additions | Coding rule 8 (third-party dependency source), what counts as a necessary knock-on change, the format and exemptions of the scope declaration, handling out-of-scope findings |
| User rule, 2026-12-09 | `EB-1`..`EB-3`: behaviour the requirement and recorded decisions leave unspecified keeps its existing behaviour |
| User rule, 2026-12-10 | `EB-4`: look for existing logic before designing, and reuse it where possible |

## Coding rules

1. **Scope:** make only the changes the requirement explicitly asks for or the implementation needs. Do not add features nobody asked for, and do not refactor, reformat or "improve" unrelated code. A bug fix does not clean up the surrounding code; a simple feature needs no extra configurability.
2. **Comments and docs:** do not add comments, doc comments or type annotations to code you did not change; write comments only where the logic is not self-evident.
3. **Defensive coding:** do not add error handling, fallbacks or validation for cases that cannot happen. Trust internal code and framework guarantees; validate only at system boundaries (user input, external interfaces). "Minimal" is about scope, not quality: validation, error handling and security checks that the requirement needs cannot be skipped.
4. **Abstraction:** do not build helpers, utility classes or abstraction layers for one-off operations, and do not design for hypothetical future needs. Complexity is the minimum the current task needs; if it fits in the existing structure, do not create new files.
5. **Surgical changes:** follow the style of the file you are in. Point out unrelated dead code or problems you see; do not delete them. Clean up only the imports, variables and functions your own change made unused.
6. **Think first:** state the key assumptions before you start. When the requirement can be read several ways, list them instead of silently picking one; propose a simpler approach when there is one. Stating assumptions settled by recorded decisions or your recommendation is not a pause point — proceed straight to execution unless an unresolved hard HITL gate in `<loome>/core/rules/asking-the-user.md` holds.
7. **Verifiable goals:** turn the task into checkable results, for example write a reproducing test before fixing (required for user feedback: `FB-1`..`FB-3` in [following-development-process](../skills/following-development-process/references/feedback-test-first.md)). For multi-step tasks, state how each step is checked.
8. **Third-party dependency source:** do not modify third-party dependency source on your own. That includes upstream CLI and SDK source, local build directories, `node_modules`, vendor directories, and patches and local forks maintained for upstream. When the requirement seems to need such a change, first explain the reason, the change, and an alternative that leaves upstream alone, and change it only after the user explicitly agrees.

## Unspecified behaviour keeps existing behaviour

Applies to design and implementation alike: technical designs, plans, code, docs and configuration. The requirement (PRD, design) and recorded decisions say what changes; anything they do not explicitly address keeps the behaviour it had before the change. An explicit requirement or recorded decision always wins over existing behaviour.

When: `D` designing or planning a change, `I` implementing it.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| `EB-1` | **Keep existing behaviour:** every behaviour the change touches that neither the requirement nor a recorded decision explicitly addresses (defaults, edge cases, error handling, display, ordering, permissions and the like) works as it did before the change; no new behaviour is invented for unspecified cases. | D, I | Must-fix |
| `EB-2` | **Cite it:** when a needed behaviour is unspecified, the existing behaviour is found in the code or commit before the change and cited (file:line or commit) in the design, plan or requirement record. | D, I | Must-fix |
| `EB-3` | **Ask only when history cannot decide:** when keeping the existing behaviour would conflict with the requirement or a recorded decision, or there is no existing behaviour (the feature is new), the behaviour is an unresolved product decision, a hard HITL gate (`HITL-2` in [asking-the-user.md](asking-the-user.md)): ask with a recommendation and never pick silently. In every other case keep the existing behaviour without asking. | D, I | Must-fix |
| `EB-4` | **Look for existing logic first, then reuse it:** before a new design is proposed, the existing logic for the same or a similar job is searched for (in the released branch, across the repos involved) and the design says what was found (file:line or commit) or that there is none. Where it exists the design reuses it, and lists every difference from it with the requirement or recorded decision that calls for the difference; a difference with no such basis is dropped. A question to the user about such a difference states what the existing logic does. | D | Must-fix |

## Necessary knock-on changes

These are in scope: syncs the project rules require (directory indexes, back links), callers affected by an interface change, comments and docs made stale by a behaviour change, and the tests this change needs. Everything else is out of scope.

## Declare the scope before implementing

For changes across files, modules or repos, list before implementing:

- the files or modules you plan to change, and the requirement point or knock-on reason for each;
- what you explicitly will not do;
- key assumptions and open questions.

Small single-file changes with a clear intent can skip this. Write the declaration in the plan, the requirement record or the MR description and continue implementing without waiting for approval (unless scope must grow beyond the authorized requirement or hits a hard HITL gate in `<loome>/core/rules/asking-the-user.md`); reviews check the change against it. When the scope must grow during implementation, update the declaration first and say why; growth beyond the requirement itself is confirmed with the user first.

## Out-of-scope findings

When you find defects, dead code or possible improvements unrelated to this requirement, list their location and impact in the reply or handoff. Items that need follow-up go into the requirement record or the intake queue (the `triaging-intake` skill, linked `derived_from` the current item); do not fix them in this change.
