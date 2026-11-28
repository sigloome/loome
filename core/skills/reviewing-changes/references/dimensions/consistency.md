# Consistency and reuse

Updated: 2026-10-16. Checks whether the change reuses existing repository capabilities and conforms to existing conventions. Enabled when adding utility functions, components, styles or wrappers, or calling existing repository capabilities.

Sources: [Google: Consistency](https://google.github.io/eng-practices/review/reviewer/looking-for.html) (the style guide first, then consistency with surrounding code; existing inconsistencies are followed up separately), [VirtusLab Visdom](https://docs.visdom.virtuslab.com/visdom-code-review/what-it-catches) (convention drift), [code-slop](https://skillselion.com/skills/asyrafhussin/agent-skills/code-slop) (style fingerprint).

This document applies to test code as well. Check by these steps:

1. **List the new elements**: the files, classes, public methods and config items added or moved in this change.
2. **Compare each against the written conventions**: for each new element, look in the repository's written conventions (AGENTS.md, repository skills, coding conventions) for applicable directory, naming and layering rules, and list in the conclusion "element -> rule consulted -> conforms or not". Where a written rule exists and is not followed, report under CS-3.
3. **Then look at similar implementations**: search the repository for similar implementations, used for CS-1, CS-2 and for the CS-3 judgement when no written rule exists, with the locations of the existing implementations attached to the conclusion.

When written conventions disagree with existing code, the written conventions prevail: existing counter-examples (including old classes in the same directory as the new code) cannot serve as grounds for the new code conforming to conventions, and can only be recorded as out-of-scope findings.

| ID | Check | Corresponding standard | Default level |
|---|---|---|---|
| CS-1 | Duplicate Code: did not reuse the repository's existing utility functions, components, wrappers or constants and re-implemented one | Fowler smell: Duplicate Code; [CWE-1041](https://cwe.mitre.org/data/definitions/1041.html) Use of Redundant Code | Must-fix |
| CS-2 | Bypasses the project's existing unified entry points (request wrapper, config reading, authentication, logging) | Local addition (no corresponding public standard) | Must-fix |
| CS-3 | Inconsistent with the repository's existing conventions: directory structure, layering, error-handling approach, naming style | Google: Consistency; the naming part corresponds to [CWE-1099](https://cwe.mitre.org/data/definitions/1099.html) Inconsistent Naming Conventions for Identifiers | Suggestion |

Do not report: inconsistencies in existing code itself (record as out-of-scope findings, not required to be fixed in this change); exceptions the business repository rules explicitly allow; deviations the requirement or plan explicitly agrees (such as keeping the other side's naming or error codes for cross-repository consistency), but the conclusion must note the basis.
