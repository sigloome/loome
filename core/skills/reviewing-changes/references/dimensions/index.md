# Review dimensions

Each document is a review document that can be issued independently to a review Agent: sources, check items (with IDs, corresponding standards and default levels), and what not to report. When to enable which documents, and how to dispatch and verify, are in the [dimension-by-dimension review process](../review-process.md).

- [hygiene.md](hygiene.md): change hygiene: scope (SC), complexity and over-engineering (CX), comments and naming (CN). Mainly based on the diff and the scope declaration.
- [behavior.md](behavior.md): behavior: correctness (CR), error handling (EH). Mainly based on upstream and caller source and interface contracts.
- [consistency.md](consistency.md): consistency and reuse (CS). Mainly based on similar implementations repo-wide and written conventions.
- [verification.md](verification.md): tests and delivery evidence: tests (TS), requirement conformance and delivery (DV), including decision conformance (DV-11). Mainly based on test code, requirement sources and records, the recorded decisions, and build artifacts.
- `<loome>/core/delivery-workflow/docs/test-rubric.md`: tests as the definition of done (TD): each acceptance criterion and bug has its named test, red-then-green for bugs, recorded runs for the item, the diff and the full-suite policy. Mainly based on `delivery.py test status` output and `testrun` records. It lives with the delivery workflow because the development flow applies the same checks.
- `<loome>/core/delivery-workflow/docs/test-coverage-rubric.md`: test coverage, chain fidelity and authoring completeness (TC, TA): sociable chain tests across changed seams, external-only mock discipline, bugfix seam-layer reproduction, layer/boundary plan, equivalence classes, boundaries, complex decision tables/state machines, risk-tag negative cases, external-call failure handling, and assertion strength. Kept separate from `test-rubric.md` by evidence source (diff + production/test code) and to stay within the 25-clause limit.

## Numbering and corresponding standards

Numbering follows the practice of [OWASP ASVS](https://owasp.org/www-project-application-security-verification-standard/): keep local IDs for review Agents to cite clauses, and mark the public standard in the "Corresponding standard" column. Prefer [CWE](https://cwe.mitre.org/) (including quality defects adopted by [ISO/IEC 5055 / CISQ](https://www.it-cisq.org/standards/code-quality-standards/)), [Fowler's code smells](https://refactoring.guru/refactoring/smells), the test smells of [xUnit Test Patterns](http://xunitpatterns.com/) and [tsDetect](https://testsmells.org/), and the [Google Code Review guide](https://google.github.io/eng-practices/review/reviewer/looking-for.html); item names use the terms of these standards where possible. Items with no corresponding public standard are marked "Local addition" with the source noted.

## Organization and clause-count limit

This section applies to all documents in this skill that are issued to review Agents (this directory, [frontend](../frontend/index.md), [UI](../ui.md)).

- **Merge by evidence source**: check items that need the same kind of evidence to be read during review go into the same document, so one Agent shares the investigation cost; check items that need deep investigation of different evidence are kept apart, so that an Agent does not use up its attention on earlier checks and dig shallowly on later ones.
- **At most 25 check items per document**: a table row and a numbered list item each count as 1; a reference to another section counts as that section's number of check items. When the limit is exceeded, split by evidence source and update this index and the trigger table of the review process.
- **Basis of the limit**: [IFScale](https://arxiv.org/abs/2507.11538) measured that the Claude series follows about 100% of instructions at 10 instructions, about 98%-100% at 50, and drops to about 94% at 100, with the model favoring earlier instructions. The instructions each review Agent actually carries also include the general requirements for review Agents and business repository rules; a limit of 25 keeps the total under 50. That benchmark measures simple instruction following, while review also requires depth of investigation, so the limit is set conservatively.
- When adding documents or check items, keep the same structure, and look for a corresponding public standard first.
