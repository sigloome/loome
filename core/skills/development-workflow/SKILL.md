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
3. **Locate work item & verify reality:** `delivery.py data get <requirement id>` (or `delivery.py data q --kind work_item --text …`), then read child tasks (`delivery.py tasks <work-item>`), decisions (`delivery.py data q --kind decision --brief --linked <work-item>`), `phase`, `workdir` and evidence. Verify actual git and platform state — titles, branch names and paths do not prove a link, and a permission error is not an empty result. See `<loome>/core/delivery-workflow/docs/interaction-protocol.md` for identities and handover.

## Keep going (default-continue rubric)

Follow `<loome>/core/delivery-workflow/docs/stages.md`. Reuse one TaskPlan for platform tasks, repos, file ownership, interfaces and dependencies. Delegate per `parallelism` and IS-1..4 (`<loome>/core/rules/delegation.md`).

When: `P` phase progression, `G` phase gate transition, `B` partial blocker.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| `DW-4` | Apply `<loome>/core/delivery-workflow/docs/speed-rubric.md` from plan to acceptance and retest. | P, G | Must-fix |
| `DW-1` | **Default-continue across authorized phases:** once implementation is authorized, advance automatically through all ready phases (`prepared → planned → implementing → verified → mr_ready`, plus auto-merge to controlled/personal main where applicable) without pausing between phases to ask "shall I continue?" or offering optional next-step menus; stop only at hard HITL gates (`<loome>/core/rules/asking-the-user.md`). Confirmations already given stay in force. | P | Must-fix |
| `DW-2` | **Advance only on `PASS` gate evidence:** run `delivery.py gate check --evidence <gate-evidence.json>` before advancing and `delivery.py gate advance <work-item> --phase <phase> --evidence … --by <you>` only on `PASS`, attaching output. Redo fingerprint-bound evidence (`delivery.py snapshot`) when code, docs or scope change. | G | Must-fix |
| `DW-3` | **Isolate partial blockers and continue ready work:** when a business decision, required human acceptance, credential, or unverifiable write result is missing, list the exact gap with a recommendation and keep advancing independent ready work before yielding. | B | Must-fix |
| `DW-5` | **Pre-release gates:** before `merged` and `released`, run `delivery.py gate pre-release <work-item>`; resolve open `blocks_release` items before `released` and report open `warns_release` reminders and unconfirmed modes to the user. | G | Must-fix |

- **Specs before MR:** sync each repo's formal specs in its format; verify mechanically (`delivery.py check-specs`) and semantically against the current fingerprint (`delivery.py snapshot`). Untracked docs do not count.
- **Work sessions & proposals:** start a session at actual start time with task revision; end on switch/pause/wait (never back-fill). Subagents report session fields and improvement proposals ("found during development"; "tentative" does not count); the coordinator records them.
- **UI & bug gates:** pages need `ui_basis` (with frontend task cards) at `planned`, `render` at `verified`, and `design_check` + `proposals` before test deploy. Bugs set `"kind": "bug"` and require `root_cause` + `fix_decision` at `planned`, `regression_test` from `verified`, and `reporter_notified` at `completed` (`<loome>/core/delivery-workflow/docs/bug-workflow.md`).

## Tests are the definition of done

Passing real-chain and acceptance tests define ready or fixed. In `<loome>/core/delivery-workflow/docs/` follow `tests.md`, `test-rubric.md` (TD) and `test-coverage-rubric.md` (TC, TA).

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
  G -- pass --> H{Page and API speed verified or N/A?}
  H -- no --> F
  H -- yes --> I[test run --diff base --for item]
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

Report each real state separately: development done, MR created, test deploy, acceptance, merge, release. Tasks finish on their own acceptance criteria. The review gate (`stages.md`) picks who accepts; merge to shared `main` and release require that plus explicit authorization.

Never edit business scaffolding, start commands or CI to force the process. Prove install, build, test, start and integration separately (worktrees do not isolate ports, routes, DBs or queues). External actions use existing tools and user authorization; delivery tools never deploy or call external services.
