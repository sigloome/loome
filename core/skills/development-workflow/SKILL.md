---
name: development-workflow
description: Use when starting, continuing, integrating, or preparing delivery of a development requirement in one or more repositories, including "开发这个需求", "继续实现", "准备 MR", "implement this requirement", and checking an existing development run. Not for unrelated questions or a request that only lists backlog items.
metadata:
  loome-kind: loome
---

# Development workflow

Moves authorized engineering work forward from natural-language requests. The project config chooses the requirements provider, the development method, the repos and how to verify; none of those is part of the generic protocol. The user never has to run phase commands.

`<loome>` is the install in use: `.loome` at the repo root when `.loome/install-ledger.json` exists there, otherwise `~/.loome`. The tool is `python3 -B <loome>/core/delivery-workflow/delivery.py …`; project records go through its `data` command (`delivery.py data <loome data command> …`, see `core/store/README.md`). Every command prints one JSON envelope. Run each call as one plain command with that full prefix (no shell variables, functions or loops), so it matches loome's permission rules.

## Entry and scope

1. Classify the request. Status only: read only. Requirement queries, breakdown and timesheets: the configured `requirements-management` skill. Only an explicit request to implement starts the engineering flow. Requirement discussion may be recorded locally under existing authorization, but never creates platform tasks.
2. Run `delivery.py config` and read the project config: the command prints `delivery.entrypoints` and the resolved `paths`; open `.loome/config/project.json` for `delivery.repositories` and `delivery.policies`. The paths include the requirements workdir and the provider rules. An unknown project or unsupported provider is a gap to report; never borrow another project's identity.
3. Find the iteration: `delivery.py data get <requirement id>` (legacy IDs resolve), or `delivery.py data q --kind iteration --text …`. Read its tasks (`delivery.py tasks <iteration>`), its decisions (`delivery.py data q --kind decision --brief --linked <iteration>`), `phase`, `workdir` and existing evidence. Then check reality in git and on the platform. Titles, same-name branches and same-name paths don't prove a link. A permission failure is not an empty result. Re-parenting changes the link going forward; it never rewrites where earlier work belonged. Read the interaction protocol (`<loome>/core/delivery-workflow/docs/interaction-protocol.md`) for identities and handover.

## Keep going

Follow phases and evidence (`<loome>/core/delivery-workflow/docs/stages.md`) and pick the next authorized, ready step yourself. First list the tasks, repos involved, file ownership, interfaces and dependencies; delegate in parallel only tasks whose contracts are clear, as far as the `parallelism` setting allows (`<loome>/core/rules/delegation.md`). Platform task breakdown reuses the same TaskPlan; never split a second time.

Use the configured development method and each repo's applicable skills for design, planning, implementation, review and verification. Confirmations and ways of working the user already gave stay in force; don't ask again at every phase. After the code is done and before the MR is ready, sync each repo's formal spec or requirement docs: read the actual worktree's rules and examples and keep that repo's format. Check mechanical conditions with `delivery.py check-specs`, then prove acceptance coverage with a semantic review at the current fingerprint (`delivery.py snapshot`). An accurate old spec may stay unchanged, with the reason given and the repo still linked. Untracked new docs don't count as delivered.

Record work sessions for requirement discussion, research, design and engineering (see the interaction protocol, "How work leaves time evidence"). Start a session with the actual time and the task's revision when work on a task begins; end it on switching, pausing or waiting for the user; never back-fill from the chat's time span. Subagents report task, person, event, origin device, run, actor, times, completeness and evidence, plus new rows for the improvement-proposal table (deviations from the design, no design basis, contract not enough, marked "found during development"; "tentative" doesn't count as reported). The coordinator records them. Parallel agents on one requirement are not multiplied. Daily allocation and external writes belong to requirements management.

Before advancing a phase run `delivery.py gate check --evidence <this direction's or the integration branch's gate-evidence.json>` and advance only on `PASS`, with `delivery.py gate advance <iteration> --phase <phase> --evidence … --by <you>`; include the output in your report. Requirements with pages need `ui_basis` (with front-end task cards) at `planned`, `render` at `verified`, and `design_check` and `proposals` before test deployment. For a bug, set `"kind": "bug"` in the evidence file so `gate check` applies the bug gates (`gate advance` also takes them from the iteration's `work_type`). Bugs need `root_cause` and `fix_decision` at `planned`, `regression_test` from `verified`, and `reporter_notified` at `completed` (bug workflow (`<loome>/core/delivery-workflow/docs/bug-workflow.md`)). Evidence belongs to the current requirement revision and every participating repo's fingerprint; when code, docs or scope change, redo the affected results. When a business decision, a required human acceptance, a permission or credential, or an unverifiable write result is missing, list the gap exactly and keep going with work that doesn't depend on it.

## Tests are the definition of done

A feature is ready, and a bug is fixed, exactly when the tests that encode its real chain and acceptance criteria pass. Follow this flow; the details are in `<loome>/core/delivery-workflow/docs/tests.md`. Check your work against both rubrics at each point they name: `<loome>/core/delivery-workflow/docs/test-rubric.md` (`TD-1`..`TD-12`) and `<loome>/core/delivery-workflow/docs/test-coverage-rubric.md` (`TC-1`..`TC-4`, `TA-1`..`TA-12`).

```mermaid
flowchart TD
  A[Plan: coverage table with alias.ACn, layer & mock boundary] --> B[Write tests: sociable chain + boundaries/risk/failures]
  B --> C{Bug?}
  C -- yes --> D[Repro at exposed seam: test run --item --expect fail]
  D --> E{outcome failed, on its assertion?}
  E -- "no: error, or passes" --> B
  E -- yes --> F[Implement or fix]
  C -- no --> F
  F --> G[test run --item]
  G --> H{passed, total > 0?}
  H -- no --> F
  H -- yes --> I[test run --diff base --for item]
  I --> J{passed, unmapped covered?}
  J -- no --> F
  J -- yes --> K[commit; test run --item; test status: done]
  K --> L[Independent reviews apply TD & TC/TA rubrics]
  L --> M{Merging into a main branch?}
  M -- yes --> N[test policy --trigger merge; full run when required]
  N --> O{passed, or only baseline failures?}
  O -- no --> F
  O -- yes --> P[checks verify --diff base when merge_check enabled]
  P --> Q{verdict pass or not enforced?}
  Q -- no --> F
  Q -- yes --> R[Merge]
  R --> S[Release verification: test record --env --trigger release]
```

1. **Plan (`TC-4`, `TD-1`).** Give each acceptance criterion a test named `[<alias>.AC<n>]` and declare its verification layer (`unit`, `integration-chain`, `e2e`, or `manual`) and mock boundary in the coverage table. Multi-layer feature/bugfix flows require at least one sociable/integration chain test across real internal collaborators (`TC-1`, `TC-2`), plus boundaries, complex decision tables/state transitions, risk-tag negative cases, and external call failures (`TA-1`..`TA-9`).
2. **Bugs: red run at the exposed seam first (`TC-3`, `TD-4`, `TA-8`).** Write the reproduction test at the seam where the defect manifested (not hidden behind internal mocks), record a red run (`delivery.py test run --repo <r> --item <bug> --expect fail`), and add inner unit/boundary neighbourhood cases when root cause is inside complex logic.
3. **Implement until the item's tests pass (`TD-6`):** `delivery.py test run --repo <r> --item <item>`.
4. **Before review, run the change's tests (`TD-7`, `SEL-1`..`SEL-12`):** `delivery.py test run --repo <r> --diff <base> --for <item>`. Cover every `unmapped` file (smoke/last-failures alone never mask unmapped changes).
5. **Before merging into a main branch,** run the full suite when `delivery.py test policy --repo <r> --trigger merge` says it is required, and when `merge_check` is enabled in `pipeline status` run `delivery.py checks verify --repo <r> --diff <base>` (MC rubric in `<loome>/core/delivery-workflow/docs/merge-check.md`).
6. **At release verification,** record the acceptance runs on the test environment (`delivery.py test record … --env … --trigger release`).

Never claim done, fixed or ready without a passing run from this session on the claimed commit. Cite its `TR-…` alias, list the aliases in the `tests` evidence `runs`, and check `delivery.py test status <item> --repo <r>` shows nothing `missing`. A repo with no test framework is a verification limit to report, not a pass.

Record decisions and open questions as you go (iterations and decisions (`<loome>/core/delivery-workflow/docs/iteration-record.md`)).

## Done and boundaries

Report separately and by real state: development done, MR created, test deployment, human acceptance, merge, release. A task is done by its own acceptance criteria and doesn't wait for production unless they say so; the whole delivery is judged on the project's full chain. Merge to main and release to production only after the matching test version has a person's confirmation, and only when authorized.

This skill never edits business scaffolding, start commands or CI to force the process. Install, build, test, start and business integration each need their own evidence; a same-name worktree doesn't prove isolated ports, routes, databases or queues. Before starting, check shared dependencies by the repo's handbook; run evidence links commit → build → running version → scenario. External actions use existing tools, applicable rules and the user's authorization; the delivery tools never deploy or call external services themselves.
