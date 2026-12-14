# Review standards

Updated: 2026-11-30. Applies to code review and development self-check. This document gathers source standards and supplementary rules; the specialized requirements of the business repository must still be checked together.

## Sources and completeness

| Source | Inclusion status |
|---|---|
| A team frontend review doc (the original citation is recorded in the project configuration) | Read in full on 2026-10-12 and compiled into the [frontend review standard](frontend/index.md), containing all clauses and component-format examples (split by chapter on 2026-10-16, clause text unchanged); the page showed a last-edited date of 2025-10-22 |
| Requirements added by the user on 2026-10-12 | Included: code comments in English; dialog layout and height, and visual consistency and component reuse, belong to the [UI review standard](ui.md) |
| Cross-repository development conventions | The check items below come from the general development process and do not represent the team doc's original text |
| MR review and source-check requirements confirmed by the user on 2026-10-14 | Included: requirement conformance re-check, sensitive data in responses and permission consistency; async feedback and empty-result interaction are in [UI review](ui.md). User supplements, not part of the team doc's original text |
| Requirement added by the user on 2026-10-22 | For requirements linked to the task platform, the commit message includes the source-commit keyword ([DV-8](dimensions/verification.md#requirement-conformance-and-delivery)) |
| Requirements confirmed by the user during manual acceptance on 2026-10-21 | Included in the [UI review](ui.md) sections "Display format of the same field" and "Page data sources"; local supplements with no corresponding public standard |
| Automatic feedback chain design §5.3 (2026-11-30) | Included: structured findings JSONL beside review Markdown (`RF-1`–`RF-4`) |

Frontend changes must also be checked against the [frontend review standard](frontend/index.md). When the source content is updated later, keep all substantive standards, applicable conditions and examples, and record the date of the check. The original examples contain Chinese comments; the local examples have been translated to English per the user's added requirement; other potential rule conflicts must be listed explicitly and confirmed, and not silently dropped or reworded.

## Standard categories and where they live

All review standards live together in this skill's `references/`, maintained by category: this document holds the general standards, [frontend/](frontend/index.md) holds the frontend code standards, [ui.md](ui.md) holds the UI display standards, and [dimensions/](dimensions/index.md) holds the review documents organized by evidence source that can be issued separately to review Agents. When reviewing, select review documents per the [dimension-by-dimension review process](review-process.md). The UI review must be checked whenever the UI display is involved; a new standard should be added to the matching category and the [review entry](README.md) updated.

## Code comments in English

Code comments must be in English, including inline comments, block comments, class and method doc comments (such as Javadoc, JSDoc), and the descriptions of TODO and FIXME. This rule applies to added or modified comments; bulk cleanup of historical comments is scheduled separately.

- Use clear and accurate English to explain business constraints, design reasons, boundary conditions and necessary exception handling, avoiding mere restatements of what the code literally says.
- When changing code behavior, check the related comments too, and delete stale notes or update them to match the implementation.
- Keep identifiers, protocol fields, proper nouns and business literals that must be quoted exactly; the surrounding explanation is in English.
- This rule targets code comments. The language of product copy, error messages, test input and document body is determined by their own requirements; do not change business content to satisfy the comment rule.

Example:

```java
// Skip the update when the stored name already matches the requested value.
if (Objects.equals(currentName, requestedName)) {
    return;
}
```

When reviewing, check the comments in this change and the related comments affected by it. For a comment that does not conform, point out the exact location and require it to be fixed in this change.

## Requirement conformance and source re-check

Review must check the implementation against the task platform's requirement description, acceptance criteria and linked test cases, not only against the code diff or the plan the developer wrote up. First find the source and coverage record per "Requirement sources and coverage" in the `references/development-process.md` of the `following-development-process` skill, then check:

1. Whether the plan, when drawn up, covered the requirements and cases within this scope, and whether any role, precondition, boundary, error branch or expected result was missed.
2. At review time, read the current source and check the changes relative to the plan baseline; confirm the related attachments, prototypes, supplementary notes and approved scope adjustments. Record the verification date and the source version / update time (if obtainable).
3. Whether each requirement has a corresponding implementation and verification evidence, and whether existing tests verify the required expected behavior rather than merely restating the current implementation; record manual acceptance and unexecuted items separately.
4. When the original requirement and a later confirmed decision disagree, whether the effective basis, the confirmation record and the pending write-back status are stated; a source update does not automatically mean the scope of this change has been approved to expand.

When the task platform, attachments or cases cannot be accessed, state the missing items and the verified version explicitly; code-quality review may continue, but requirement conformance must be marked incomplete or limited in a specific way, and must not be broadly claimed as checked against all requirements. When the task platform provides no test cases, say so explicitly, and add the necessary scenarios according to the confirmed acceptance criteria, without falsely presenting them as the task platform's original cases.

## Sensitive data in responses and permission consistency

When adding or adjusting interface responses, check the sensitive-data exits layer by layer, including nested objects, collections, account lists, reused VOs and fields passed through from upstream; follow the masking policy of existing interfaces in the same-permission scenario.

- Check the response-handling entry point, the field markers and the viewing permission policy together. Marking only the outer field, or only reusing the return structure, does not prove that all exits are handled per permission.
- Distinguish identities allowed to view the raw value from those that need masking; do not mask for all roles uniformly, and do not keep an over-privileged response on the ground that the page does not show a field.
- Verification must go through the response-handling boundary that actually takes effect (such as an aspect, interceptor or serializer), covering roles allowed raw values and roles requiring masking, plus nested fields and null values. Checking only that the DTO or annotation exists, or only the Service return value, is not enough to verify response protection; HTTP paths not covered by local tests must be recorded explicitly.
- Framework annotations, the permission manager and the specific field algorithm are maintained by the business repository's implementation conventions; this general standard does not prescribe a technical solution.

## Check items from development-process conventions

The following come from the general development and cross-repository collaboration conventions and are maintained separately from the team-doc source standards. Since 2026-10-16, each item has been written as a numbered check item with a default level, placed in the review documents:

| Check item | Review document it lives in |
|---|---|
| Requirement and scope | [Requirement conformance (DV-1)](dimensions/verification.md#requirement-conformance-and-delivery); [Scope (SC)](dimensions/hygiene.md#scope) |
| Repository and change boundary | [Scope (SC-8)](dimensions/hygiene.md#scope); task linkage and isolated worktrees are in the development process |
| Cross-repository contract | [Correctness (CR-4)](dimensions/behavior.md#correctness); [Cross-repository linkage (DV-5)](dimensions/verification.md#requirement-conformance-and-delivery) |
| Environment and side effects | [DV-2](dimensions/verification.md#requirement-conformance-and-delivery) |
| Configuration changes | [DV-3](dimensions/verification.md#requirement-conformance-and-delivery) |
| Verification evidence | [Tests (TS-3, TS-7)](dimensions/verification.md#tests) |
| Cross-repository delivery | [DV-6, DV-7](dimensions/verification.md#requirement-conformance-and-delivery) |
| Sensitive information | [DV-4](dimensions/verification.md#requirement-conformance-and-delivery) |
| Commit message linked to the task platform | [DV-8](dimensions/verification.md#requirement-conformance-and-delivery) |
| Backend database changes | [DV-9, DV-10](dimensions/verification.md#requirement-conformance-and-delivery) |

## Review conclusion

A conclusion should list the review scope, the check basis, the issues found and the verification limits. Missing source text, key evidence or unresolved issues must be kept explicitly, and "Review passed" must not stand in for checks not yet completed.

The conclusion for a specific requirement is written into its requirement record and linked to the commit or MR; a change to the general standards updates this document, noting the source and date.

### Structured findings JSONL

Beside every review Markdown file (`<name>.md`), write `<name>.findings.jsonl` (or `findings.jsonl` in a single-review directory) with one JSON object per line for each confirmed finding:

```json
{"id": "CR-1", "location": "src/service.py:42", "level": "must-fix", "fixed_here": true, "reusable": false, "summary": "missing null guard on response"}
```

- `id`: rubric clause ID (e.g. `CR-1`, `TS-4`, `DV-11`) or project check alias (`CK-<8 hex>`).
- `location`: `file:line` (or relative file path when whole-file).
- `level`: `must-fix`, `suggestion`, or `pending-verification` (triaged under [Review process](review-process.md#pass-conditions) and `<loome>/core/rules/asking-the-user.md` `HITL-2`/`HITL-9`: escalate to HITL only on genuine hard gates).
- `fixed_here`: `true` if fixed in this change before commit/merge, else `false`.
- `reusable`: `true` when the finding represents a recurring rule or failure mode that should become a project check; `false` for one-off issues.
- Optional fields: `summary` (redacted, at most 200 characters), `repo`, `at` (ISO timestamp), `waived_by` (decision alias), `reason`.

When: `R` review.

| ID | Check: passes when | When | Level |
|---|---|---|---|
| RF-1 | A valid JSONL findings file (`<name>.findings.jsonl` or `findings.jsonl`) sits beside the review Markdown; a zero-finding review writes an empty file | R | Must-fix |
| RF-2 | Every confirmed finding in the Markdown has a matching JSON line with `id`, `location`, `level`, `fixed_here` (boolean) and `reusable` (boolean) | R | Must-fix |
| RF-3 | `fixed_here` is updated after re-check (`true` when fixed, `false` when open or declined); unfixed findings with a stated rationale or waiver decision also record `reason` (and `waived_by` when waived) | R | Must-fix |
| RF-4 | Finding lines contain no secrets, tokens, emails, phone numbers, home-directory paths, or raw transcript text | R | Must-fix |
