# Bug workflow

Bugs and features share one workflow: the same `work_item` record (`type: bug`), the same phases, and the same 12 unified states (`intake`, `needs_info`, `deferred`, `ready`, `in_progress`, `verifying`, `released`, `done`, `declined`, `duplicate`, `cancelled`, `archived`). Bugs add evidence at a few points. This applies to loome itself, its modules, and projects built with it.

## Basis

- decisions.md, "2026-11-28 (bug workflow decisions)": the user accepted the survey's four recommendations.
- Mainstream trackers mostly add fields for bugs instead of separate states. Agent systems such as Agentless write a reproduction test first, then pick among candidate patches with it.

## Flow

1. **Report.** (Written by hand for now: the automatic collector that assembles the environment and routes the report is deferred, decisions.md, "2026-11-29 (conformance fixes: data store, review, bugs, tests)".) Whoever finds the problem (a person, a bot, the automatic feedback loop) writes a report with:
   - what happens, and what was expected;
   - steps to reproduce;
   - the environment: versions, host and its version, project and installed modules, a config summary, doctor output, recent errors.

   The report is sanitized first (no secrets, chat text or personal data) and confirmed by the reporter before it is sent. Automatic signals are grouped by fingerprint and become a report only past a threshold.
2. **Route to the owner.** Each component registers its report channel and owner, so the reporter needn't know where to send it:
   - problems in loome itself go to issues on loome's GitLab mirror (the GitLab copy of the loome repository, which loome's `main` is pushed to), where colleagues can reach them (decisions.md, "2026-11-28 (bug workflow decisions)");
   - problems in a project go to the platform the project's config names.

   The owner takes the report into [work items](intake.md) (`delivery.py work-item add`): `source` by channel, the original report's ID or link in `ref`, `--type bug` (raw provenance stays on the linked private `FB-` `feedback` sidecar).
   - Route every test-found fix per [IS-1..4](../../rules/delegation.md). For slowdowns carry the [speed matrix](speed-rubric.md) from real red reproduction through optimization and same-condition regression. A stub can help isolate a cause but cannot settle a timing report.
3. **Reproduce (before accepting).** Set up an environment from the report and reproduce the problem.
   - Keep the evidence: a repro script or a failing test, plus the environment it ran in. Record it with `work-item repro`. The failing test names the bug's alias (`[WI-…]`), and a red run is recorded before the fix: `delivery.py test run --repo <r> --item <bug> --expect fail` ([tests.md](tests.md)).
   - The autopilot does this first, with one `repro` run, before the owner is asked anything about the bug ([intake.md](intake.md#automatic-reproduction), D-52037868). The owner then decides with the evidence at hand.
   - If that run finishes and the bug does not appear, the bug is declined automatically with the reason code `cannot_reproduce`. `work-item list --reason-code cannot_reproduce` lists those bugs with what was tried; `work-item edit <item> --review --note "<new information>" --by <who>` reopens one and allows one more attempt. No reporter is told automatically.
   - A run that could not be carried out (a missing database, credential, device or service, a denied command, a crash or a timeout) says nothing about the bug and never declines it: the owner is asked, and told what is missing. Prefer a unit or stubbed test where the real service is unavailable.
   - Mark repeated reports `duplicate`.
   - Accept only after it reproduces. Starting it moves the `work_item` (`type: bug`) into development (`in_progress`).
4. **Root cause, candidate fixes, decision (before work starts).**
   - Write down why it happens.
   - By default, list about two candidate fixes and run a small benchmark on the repro test and related tests, following the trial and benchmark steps of the technology-selection practice.
   - When one fix is obvious you may skip the comparison, but write down why.
   - Record the chosen fix and why.
5. **Implement and verify.** As for features. Also: the repro test that failed now passes and stays in the test suite as a regression test. `delivery.py test status <bug>` shows `red_then_green: true`; the bug is fixed exactly when that holds, the item's tests pass ([test-rubric.md](test-rubric.md), TD-4 and TD-5), and verification passes on the surface where the bug was reported (`DP-11` / `UV-1`, D-42c54d5c). For a UI-reported bug, `red_then_green` unit, API, or DB tests alone never close the bug even when the fix is backend-only, config-only, or a DB/data migration; attach real-UI proof or keep it explicitly unverified.
6. **Release and tell the reporter.** After release, notify the reporter and keep a record of it; only then is it done.

## Bugs found while walking through unfinished work

A bug the user reports in a session on a requirement still in development skips intake and gets no iteration of its own: it is a task under that requirement's iteration, reproduced and fixed on its feature branch (skill `handling-walkthrough-feedback`). Root cause, fix decision and regression test apply as above and are kept on the task.

## Relation to existing parts

A project's own bug-reporting and bug-handover skills (named in its config or guide) still apply for reporting and status handover; this workflow adds the reproduction, root-cause and regression-test evidence.

## Production incidents

Stop the damage outside the workflow first (roll back, switch off a flag); don't wait for reproduction or research. The post-mortem then creates a bug item, which passes every gate above, none skipped.

## Evidence

These keys add to the phase evidence in [stages.md](stages.md). `delivery.py gate` checks them when the evidence file has `"kind": "bug"` or the work item has `type: bug` (or legacy `work_type: bug`).

| Point | Key | Content |
| --- | --- | --- |
| before intake accept | `repro` (on the intake item) | repro script or failing test, and its environment |
| entering `planned` | `root_cause`, `fix_decision` | the root cause; `fix_decision.candidates` (two or more, each `{"name", "result"}`: the candidate and its benchmark result) or `fix_decision.skip_reason`; `fix_decision.choice` and why |
| entering `verified` and later | `regression_test` | the repro test passes and stays in the suite; `runs` lists the red and the green `TR-…` aliases |
| entering `completed` | `reporter_notified` | the record of telling the reporter |

"Before work starts" in the decision means `planned`; "before release" means `verified`.
