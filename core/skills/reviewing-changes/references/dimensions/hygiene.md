# Change hygiene: scope, complexity, comments and naming

Updated: 2026-10-16. Checks whether the change contains only what the requirement needs, whether it is more complex than necessary, and whether comments and naming are appropriate. Mainly based on the diff, the requirement and the scope declaration; always enabled.

Sources: [Anthropic Overeagerness](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices) (scope, comments, abstraction), [Karpathy-inspired CLAUDE.md](https://github.com/forrestchang/andrej-karpathy-skills/blob/main/CLAUDE.md) (surgical changes), [mcp.directory](https://mcp.directory/blog/stop-claude-code-over-engineering-2026) (rejecting unrequested files, fallbacks and helpers), [Google: Complexity, Comments, Naming](https://google.github.io/eng-practices/review/reviewer/looking-for.html), [`pr-review-toolkit`](https://github.com/anthropics/claude-code/tree/main/plugins/pr-review-toolkit) (code-simplifier, comment-analyzer), [code-slop](https://skillselion.com/skills/asyrafhussin/agent-skills/code-slop) (premature interfaces); the corresponding standards are in each table.

Read the requirement and acceptance criteria first; when there is a scope declaration (plan, MR description), read it too. Elements declared as new in a plan or spec must be checked against this document as well, and are not automatically exempt because "the plan said so".

## Scope

| ID | Check | Corresponding standard | Default level |
|---|---|---|---|
| SC-1 | Irrelevant Code: every changed file or hunk can be traced to the requirement, the acceptance criteria or a necessary related change (index and reference sync the project requires, affected callers, stale comments and docs, required tests); what cannot be traced should be deleted or its reason explained. A test whose level differs from the declared one but serves the same acceptance intent is not out of scope | [CWE-1164](https://cwe.mitre.org/data/definitions/1164.html) Irrelevant Code | Must-fix |
| SC-2 | Unrelated refactoring, formatting, renaming or dependency upgrades mixed in | Local addition (Anthropic Overeagerness: scope) | Must-fix |
| SC-3 | Files added beyond the requirement: scripts, summary documents, examples, backup files | Local addition (mcp.directory) | Must-fix |
| SC-4 | Leftovers: debug output, commented-out code, temporary files, and dead code (Dead Code), unused imports and variables caused by this change | [CWE-1085](https://cwe.mitre.org/data/definitions/1085.html) Excessive Volume of Commented-out Code; [CWE-561](https://cwe.mitre.org/data/definitions/561.html) Dead Code; [CWE-563](https://cwe.mitre.org/data/definitions/563.html) Assignment to Variable without Use; Fowler smell: Dead Code | Must-fix |
| SC-5 | Existing code unrelated to the requirement was deleted (including seemingly useless dead code); it should be restored and raised separately as an out-of-scope finding | Local addition (Karpathy-inspired CLAUDE.md: surgical changes) | Must-fix |
| SC-6 | Inconsistent with the scope declaration: did what the declaration said not to do, or went beyond the declaration without explaining why | Local addition (scope declaration) | Must-fix |
| SC-7 | Cross-file changes without a scope declaration | Local addition (scope declaration) | Suggestion |
| SC-8 | Included pre-existing working-tree changes unrelated to this task | Local addition (working-tree convention) | Must-fix |
| SC-9 | Invented behaviour: a behaviour the requirement and recorded decisions do not address differs from its pre-change behaviour; restore the existing behaviour, or raise it as an open product decision when there is none or keeping it conflicts (`EB-1`..`EB-3` in `<loome>/core/rules/change-scope.md`). Also: new logic that duplicates or departs from existing logic for the same job with no requirement or decision behind it (`EB-4`) | Local addition (user rules, 2026-12-09 and 2026-12-10) | Must-fix |

Do not report: related syncs the project rules require; comments, docs and tests that must be synced after changing behavior; process documents the project workflow forces to be produced (such as OpenSpec's proposal and tasks).

## Complexity and over-engineering

Judgement method: if this code were deleted or inlined, would the requirement or correctness be affected? If not, it should be deleted or the author should explain why it is kept.

| ID | Check | Corresponding standard | Default level |
|---|---|---|---|
| CX-1 | Speculative Generality: an interface, abstract class, factory or strategy with only one implementation | Fowler smell: Speculative Generality | Must-fix |
| CX-2 | Speculative Generality: parameters, config items, switches, extension points or generic parameters with no user (reserved for imagined requirements) | Fowler smell: Speculative Generality | Must-fix |
| CX-3 | A new dependency added where existing dependencies or the standard library could already do it | Local addition (Anthropic Overeagerness: abstraction) | Must-fix |
| CX-4 | Lazy Class / Lazy Element: a helper or utility function extracted outside the project's prescribed layering, called only once and not improving readability | Fowler smell: Lazy Class | Suggestion |
| CX-5 | Middle Man: a wrapper or forwarding layer that adds no behavior | Fowler smell: Middle Man | Suggestion |
| CX-6 | Excessive complexity: nesting too deep, cyclomatic complexity too high or too clever, so readers cannot quickly understand it | [CWE-1124](https://cwe.mitre.org/data/definitions/1124.html) Excessively Deep Nesting; [CWE-1121](https://cwe.mitre.org/data/definitions/1121.html) Excessive McCabe Cyclomatic Complexity | Suggestion |
| CX-7 | A new file or module created where the work could be done within existing files or structure | Local addition (Anthropic Overeagerness) | Suggestion |

Do not report: layering the project rules require (such as controller / service / validator) and methods placed at the standard location and called only once; new files when the project rules require "one class per file"; abstractions with two or more users already; extension points the requirement explicitly asks for.

## Comments and naming

| ID | Check | Corresponding standard | Default level |
|---|---|---|---|
| CN-1 | Comments that record the editing process instead of explaining the code (such as "added xxx logic", "fixed yyy", "changed per the requirement"); such information belongs in the commit message | Local addition (no corresponding public standard) | Must-fix |
| CN-2 | Inaccurate comments: comments or TODOs that disagree with the implementation or are stale. When a comment describes the behavior of upstream or another repository, open that source to check; mark as pending verification what cannot be opened | [CWE-1116](https://cwe.mitre.org/data/definitions/1116.html) Inaccurate Source Code Comments | Must-fix |
| CN-3 | Comments that restate what the code literally says, including test comments that merely restate the test method name | Fowler smell: Comments; Google: Comments | Suggestion |
| CN-4 | Comments, doc comments or type annotations added for unmodified code | Local addition (Anthropic Overeagerness: comments and docs) | Suggestion |
| CN-5 | Logic that is not self-evident (business constraints, design reasons, boundary conditions) lacking a comment explaining why | Google: Comments | Suggestion |
| CN-6 | Generic names (data, result, info, temp, Manager, Helper, Util, handleXxx, etc.) that do not express concrete meaning | Google: Naming | Suggestion |
| CN-7 | Violates [Code comments in English](../standards.md#code-comments-in-english) | Local addition (this handbook's general standards) | Must-fix |
| CN-8 | Inappropriate comment style: comment density or format clearly inconsistent with the file it is in | [CWE-1113](https://cwe.mitre.org/data/definitions/1113.html) Inappropriate Comment Style | Suggestion |

When the business repository has its own comment rules (such as "new methods get a concise comment by default"), the business repository prevails; even so, a comment should add information beyond the name, not restate the name.

Do not report: comments for regular expressions, complex algorithms and the like that truly need step-by-step explanation; names required by protocol fields or external interfaces.
