---
name: development-workflow
description: Use when starting, continuing, integrating, or preparing delivery of a development requirement in one or more repositories, including "开发这个需求", "继续实现", "准备 MR", "implement this requirement", and checking an existing development run. Not for unrelated questions or a request that only lists backlog items.
metadata:
  loome-kind: loome
---

# Development workflow

Moves authorized engineering work forward from natural-language requests. Project config chooses the requirements provider, development method, repos and verification; the user never runs phase commands.

`<loome>` is `.loome` at the repo root when `.loome/install-ledger.json` exists, else `~/.loome`. The CLI is `python3 -B <loome>/core/delivery-workflow/delivery.py …` (records via `delivery.py data …`, see `core/store/README.md`). Every command prints one JSON envelope; run each call as one plain command with that full prefix (no shell variables, functions or loops) so it matches loome's permission rules.

## Entry and scope

1. **Classify:** status-only requests stay read-only; requirement queries, breakdown and timesheets use `requirements-management`. Explicit implementation authorization starts the engineering flow (requirement discussion may be recorded locally, never creating platform tasks without authorization).
2. **Load config:** run `delivery.py config` for `delivery.entrypoints` and resolved `paths`, and read `.loome/config/project.json` for `delivery.repositories` and `delivery.policies`. Report an unknown project or unsupported provider; never borrow another project's identity.
3. **Locate iteration & verify reality:** `delivery.py data get <requirement id>` (or `delivery.py data q --kind iteration --text …`), then read tasks (`delivery.py tasks <iteration>`), decisions (`delivery.py data q --kind decision --brief --linked <iteration>`), `phase`, `workdir` and evidence. Verify actual git and platform state — titles, branch names and paths do not prove a link, and a permission error is not an empty result. See `<loome>/core/delivery-workflow/docs/interaction-protocol.md` for identities and handover.

## Keep going (default-continue rubric)

Follow `<loome>/core/delivery-workflow/docs/stages.md` and advance all ready authorized phases yourself without stopping mid-chain. List tasks, repos, file ownership, interfaces and dependencies once; delegate independent tasks in parallel per `parallelism` (`<loome>/core/rules/delegation.md`). Platform breakdown reuses the same TaskPlan.

When: `P` phase progression, `G` phase gate transition, `B` partial blocker.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| `DW-1` | **Default-continue across authorized phases:** once implementation is authorized, advance automatically through all ready phases (`prepared → planned → implementing → verified → mr_ready`, plus auto-merge to controlled/personal main where applicable) without pausing between phases to ask "shall I continue?" or offering optional next-step menus; stop only at hard HITL gates (`<loome>/core/rules/asking-the-user.md`). Confirmations already given stay in force. | P | Must-fix |
| `DW-2` | **Advance only on `PASS` gate evidence:** run `delivery.py gate check --evidence <gate-evidence.json>` before advancing and `delivery.py gate advance <iteration> --phase <phase> --evidence … --by <you>` only on `PASS`, attaching output. Redo fingerprint-bound evidence (`delivery.py snapshot`) when code, docs or scope change. | G | Must-fix |
| `DW-3` | **Isolate partial blockers and continue ready work:** when a business decision, required human acceptance, credential, or unverifiable write result is missing, list the exact gap with a recommendation and keep advancing independent ready work before yielding. | B | Must-fix |

- **Specs before MR:** after code is done and before MR ready, sync each repo's formal specs in that repo's format; verify mechanically with `delivery.py check-specs` and semantically against the current fingerprint (`delivery.py snapshot`). Untracked docs do not count as delivered.
- **Work sessions & proposals:** start a work session at actual start time with the task revision; end on switching, pausing or waiting (never back-fill from chat span). Subagents report session fields and improvement-proposal rows ("found during development"; "tentative" does not count); the coordinator records them without multiplying parallel agents.
- **UI & bug gates:** pages require `ui_basis` (with frontend task cards) at `planned`, `render` at `verified`, and `design_check` + `proposals` before test deploy. Bugs set `"kind": "bug"` in gate evidence and require `root_cause` + `fix_decision` at `planned`, `regression_test` from `verified`, and `reporter_notified` at `completed` (`<loome>/core/delivery-workflow/docs/bug-workflow.md`).

## Tests are the definition of done

A feature is ready, and a bug is fixed, exactly when the tests encoding its real chain and acceptance criteria pass (`<loome>/core/delivery-workflow/docs/tests.md`; rubrics `<loome>/core/delivery-workflow/docs/test-rubric.md` `TD-1`..`TD-12` and `<loome>/core/delivery-workflow/docs/test-coverage-rubric.md` `TC-1`..`TC-4`, `TA-1`..`TA-12`).

```mermaid
flowchart TD
  A[Plan: coverage table alias.ACn, layer & mock boundary] --> B[Write tests: sociable chain + boundaries/risk/failures]
  B --> C{Bug?}
  C -- yes --> D[Repro at exposed seam: test run --item --expect fail]
  D -- assertion fail --> F[Implement or fix]
  D -- error/pass --> B
  C -- no --> F
  F --> G[test run --item; total > 0]
  G -- fail --> F
  G -- pass --> I[test run --diff base --for item]
  I -- fail/unmapped --> F
  I -- pass --> K[Commit + test status: done + Reviews TD & TC/TA]
  K --> M{Merge to main?}
  M -- yes --> N[test policy --trigger merge + checks verify --diff base]
  N -- pass --> R[Merge + test record --env --trigger release]
  N -- fail --> F
```

1. **Plan (`TC-4`, `TD-1`):** give each acceptance criterion a test named `[<alias>.AC<n>]` with verification layer and mock boundary; multi-layer flows require at least one sociable/integration chain test (`TC-1`, `TC-2`), plus boundaries, risk-tag negative cases, and external call failures (`TA-1`..`TA-9`).
2. **Bugs: red run at exposed seam first (`TC-3`, `TD-4`, `TA-8`):** `delivery.py test run --repo <r> --item <bug> --expect fail`.
3. **Implement until green (`TD-6`):** `delivery.py test run --repo <r> --item <item>`.
4. **Before review (`TD-7`, `SEL-1`..`SEL-12`):** `delivery.py test run --repo <r> --diff <base> --for <item>` (cover every `unmapped` file).
5. **Before merging to a main branch:** run full suite when `delivery.py test policy --repo <r> --trigger merge` requires it, and when `merge_check` is enabled in `pipeline status`, run `delivery.py checks verify --repo <r> --diff <base>` (`<loome>/core/delivery-workflow/docs/merge-check.md`).
6. **At release verification:** `delivery.py test record … --env … --trigger release`.

Never claim done, fixed or ready without a passing run from this session on the claimed commit: cite its `TR-…` alias in `tests` evidence `runs` and verify `delivery.py test status <item> --repo <r>` has nothing `missing`. Record decisions and open questions as you go (`<loome>/core/delivery-workflow/docs/iteration-record.md`).

## Done and boundaries

Report each real state separately: development done, MR created, test deployment, acceptance, merge, release. A task finishes on its own acceptance criteria. The review gate (stages.md) says who accepts: a person or an independent agent. Merge to shared `main` and release only after that and explicit authorization.

Never edit business scaffolding, start commands or CI to force the process. Prove install, build, test, start and business integration separately (worktrees do not isolate ports, routes, DBs or queues). External actions use existing tools and user authorization; delivery tools never deploy or call external services themselves.
