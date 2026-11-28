# Behavior: correctness and error handling

Updated: 2026-10-16. Checks whether the change correctly implements the requirement and interface contract, and whether errors are exposed and handled correctly, neither silently swallowed nor over-defended. Mainly based on upstream and caller source and interface contracts; enabled when the change contains code.

Sources: [Anthropic `code-review` plugin](https://github.com/anthropics/claude-code/tree/main/plugins/code-review) (review only changed lines, report only certain issues), [Anthropic Prompting best practices](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices) (do not speculate about unopened code; do not hard-code to pass tests; validate only at system boundaries), [`pr-review-toolkit` silent-failure-hunter](https://github.com/anthropics/claude-code/blob/main/plugins/pr-review-toolkit/agents/silent-failure-hunter.md) (silent failures, overly broad catches, unexplained fallbacks), [VirtusLab Visdom](https://docs.visdom.virtuslab.com/visdom-code-review/what-it-catches) (hallucinated APIs), [ezyang: Code review as human alignment](https://blog.ezyang.com/2025/12/code-review-as-human-alignment-in-the-era-of-llms/) (over-defense), [Google: Functionality](https://google.github.io/eng-practices/review/reviewer/looking-for.html); the corresponding standards are in each table.

The requirement and contract are as in the latest finalized requirement or plan, and the conclusion lists the documents relied on; when documents conflict with each other, point out the conflict and mark it pending verification. When building or running is impossible, a conclusion may be given by checking the source, with the fact that it was not built noted in the limits.

## Correctness

| ID | Check | Corresponding standard | Default level |
|---|---|---|---|
| CR-1 | Logic errors: certainly wrong results for some inputs; unhandled boundaries such as null, zero, upper limits, concurrency | Google: Functionality | Must-fix |
| CR-2 | Cannot compile or run: syntax or type errors, missing imports or dependencies | Local addition (Anthropic code-review plugin) | Must-fix |
| CR-3 | Hallucinated APIs: calls to APIs, methods, fields, config items or interface paths that do not exist or do not match the actual dependency version; must be confirmed against the dependency version, source or official docs | Local addition (VirtusLab: hallucinated API); the deprecated-API part corresponds to [CWE-477](https://cwe.mitre.org/data/definitions/477.html) Use of Obsolete Function | Must-fix |
| CR-4 | Inconsistent with the requirement or interface contract: field names, types, nulls, error codes, authentication, pagination or write-operation semantics | Local addition (cross-repository contract) | Must-fix |
| CR-5 | Security issues: injection, missing authorization, sensitive information written to logs or responses; when adding or adjusting interface responses, check item by item per [Sensitive data in responses and permission consistency](../standards.md#sensitive-data-in-responses-and-permission-consistency) | [CWE-89](https://cwe.mitre.org/data/definitions/89.html) SQL Injection and other injection classes; [CWE-862](https://cwe.mitre.org/data/definitions/862.html) Missing Authorization; [CWE-532](https://cwe.mitre.org/data/definitions/532.html) Insertion of Sensitive Information into Log File | Must-fix |
| CR-6 | An implementation hard-coded only to pass particular tests or data, which does not hold for other legitimate inputs | Local addition (Anthropic Prompting best practices: avoid hard-coding) | Must-fix |

## Error handling

| ID | Check | Corresponding standard | Default level |
|---|---|---|---|
| EH-1 | Silent failure: empty catch, logging only and continuing, returning null / default value / empty collection on error so the caller cannot tell success from failure | [CWE-390](https://cwe.mitre.org/data/definitions/390.html) Detection of Error Condition Without Action; [CWE-1069](https://cwe.mitre.org/data/definitions/1069.html) Empty Exception Block | Must-fix |
| EH-2 | Catching generic exceptions: catch scope too broad, possibly swallowing unrelated errors | [CWE-396](https://cwe.mitre.org/data/definitions/396.html) Declaration of Catch for Generic Exception | Must-fix |
| EH-3 | Fallbacks or degradation not requested or explained (including mocks and fake data in production code) that mask real problems | Local addition (silent-failure-hunter: inappropriate fallbacks) | Must-fix |
| EH-4 | Improper exception handling: errors that should propagate upward are swallowed locally; no notice at all after retries are given up | [CWE-755](https://cwe.mitre.org/data/definitions/755.html) Improper Handling of Exceptional Conditions | Must-fix |
| EH-5 | Improper input validation: system boundaries (user input, external interfaces, files, network) lacking necessary validation or error handling | [CWE-20](https://cwe.mitre.org/data/definitions/20.html) Improper Input Validation | Must-fix |
| EH-6 | Over-defense: null checks where the type or calling convention already guarantees non-null, repeated validation between internal calls | Local addition (Anthropic Overeagerness: defensive coding; ezyang) | Suggestion |
| EH-7 | Error logs lacking the context needed for locating, or at the wrong level; unclear user-facing messages | Local addition (silent-failure-hunter: logging quality) | Suggestion |

Judgement points:

- The line between EH-5 and EH-6: data from outside the system needs validation; data from an internal path already validated does not need repeated validation.
- Defaults at system boundaries must state whether failure rejects (fail-closed) or lets through (fail-open); for write operations or permission guards the default should be to reject.
- The layer where a fallback sits must match the origin in the requirement: the default semantics agreed on the server cannot be a basis for adding another fallback on the client.

Do not report: fallbacks and degradation that the requirement or project rules explicitly require and whose layer matches the origin (the origin must be citable); existing error mappings the plan explicitly requires to be kept (may be listed as out-of-scope findings, not reported under EH-7).
