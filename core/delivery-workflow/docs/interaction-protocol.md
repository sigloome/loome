# Interaction protocol: requirements management and development workflow

How `requirements-management` and `development-workflow` hand work to each other: stable identities, handover objects, phase sync, work time, daily settlement and timesheet sync. Back to [delivery-workflow](../README.md).

## Purpose and scope

- `development-workflow` produces engineering facts. `requirements-management` owns work items, daily person-day allocation and registration on external platforms.
- They hand over through shared records, never through chat context, requirement titles, branch names or two separately kept states.
- The two skills are instructions for one agent, not two services. A single coordinator reads the skill, calls `loome data`, `delivery.py` and the provider's tools. Subagents return their own work and evidence; only the coordinator writes to external platforms. There is no message bus, timer or extra service.
- Provider and method names stay out of the identity rules. Provider specifics live in `adapters/<tool>/requirements/` and `adapters/<tool>/timesheet/`.

## Where shared records live

All shared state goes through `loome data` (see `core/store/README.md`). Neither skill keeps its own database or ledger.

| Role | loome record | Notes |
| --- | --- | --- |
| requirement / epic | `work_item` (`WI-`) | stable ID; title changes never affect links |
| child task / item | `work_item` with `parent` = its parent `WI-` | one parent, many children and repos |
| external identity | `external_refs` on the `work_item` | see Stable identity |
| work session | `note`, `note_type: work_session` | private, stays on the machine |
| manual correction | `note`, `note_type: adjustment` | never edits the original session |
| daily allocation | `note`, `note_type: allocation` | one per person + date + timezone, versioned |
| sync intent | `note`, `note_type: sync_intent` | saved as `unknown` before dispatch |
| sync receipt | `note`, `note_type: sync_receipt` | write result and read-back evidence |
| phase gate evidence | `gate-evidence.json` in the iteration's workdir | checked by `delivery.py gate check/advance` |

Writes and revisions:

- Every write is a new version; old versions stay (`loome data history`).
- Optimistic concurrency is per record: `update <ref> --expect-rev N`. A stale revision fails with exit 3; read the record again and redo the change. There is no global revision.
- Request idempotency: `add … --op-id ID`. Repeating the same op ID returns the first result. Use a fresh op ID for a new request, never reuse one for different content.
- Reads (`get`, `q`, `history`) never initialise the store, start a timer or write externally.
- An unknown `schema` in the envelope or the delivery config is an error, not a guess.

Pure computations run through `delivery.py` with a JSON payload on stdin; they read and write nothing:

| Command | Payload keys | Result |
| --- | --- | --- |
| `summary` | `records`, `reporting_timezone` | per person and day: `weights` by requirement (seconds), `unassigned_seconds`, `source_ids`, `issues` |
| `allocate` | `daily_budget`, `requirement_weights`, `precision` (default `0.01`), `fixed` | `allocations`, `unallocated`; allocations + unallocated = budget |
| `prepare-sync` | `allocation`, `remote_snapshot`, `previous_receipt` | `prepared`, `noop` or `blocked`, with identity, baseline, target, delta, operation ID |
| `snapshot` | `repo_path` | HEAD, fingerprint, tracked and changed files, repo identity |
| `check-specs` | `repo_path`, `profile`, `attestations` | `passed`, `blocked` or `stale`, with issues |

Data stays on the machine for private records (`note`, `feedback`, and `work_item` records with `visibility: "private"`); project export leaves them out (and `work_item` raw unpromoted `telemetry` stays machine-local unless `--include-telemetry`). Removing a worktree removes no records. When a repo path in a record goes stale, rebind it and verify the git origin. Devices collect work independently; bringing history from another device is an explicit `loome data merge … --include-private` that keeps event, allocation and receipt IDs. Remote write authority is separate from local collection (see Multi-device contributions).

## Stable identity and binding revision

| Identity | Rule |
| --- | --- |
| iteration ID / task ID | loome record IDs; never derived from titles or paths |
| `external_refs` entry | provider + instance + workspace + entity type + entity ID, string form `<provider>:<workspace>:<entity>:<id>` (instance implied by the provider adapter unless it says otherwise); never a bare number |
| person ID | internal person identity, linked to a confirmed platform user; never inferred from the OS user name |
| repo ID / checkout | logical repo identity vs this checkout; a physical path is a mutable locator |
| run ID / actor ID | one execution and the main or sub agent; a task can have many runs |
| event ID / work session ID | dedup key; same ID + same content is a no-op, same ID + different content is a conflict |
| binding revision | the task record's `rev` (its `parent` and `external_refs`) when the work happened; once recorded it is never silently replaced |

- Renaming a requirement changes no links. On start or resume, read the iteration, its tasks and their parent relations back by full external reference.
- Permission errors, deletions or changed links are never treated as "not created" and never lead to a replacement object.
- Changing provider is an explicit migration: keep the old reference, add the new one. Never merge by matching titles.
- Re-parenting or splitting a task writes a new task version (a new binding revision). It affects only later work by default. History is read by the binding at the time. Re-attributing history needs a recorded reason, scope and new revision, and settled days must be reconciled.
- Work with no valid binding goes to an unattributed list; never attach it to whatever iteration is open.

## Handover objects and ownership

| Handover | Producer | Content and consumer |
| --- | --- | --- |
| RequirementContext | requirements management | fixed iteration/task identity, source revision, acceptance, links; consumed by development workflow |
| TaskPlan and run | development workflow | business acceptance mapped to technical tasks, repos, file ownership, interface dependencies, this run; requirements management reuses the same plan on the platform |
| work sessions / ExecutionReport | both skills record sessions; development workflow writes the report | discussion and engineering sessions with attribution and summary; commit set, specs, tests, docs, deploys, human review facts, daily summary, suggested status |
| DailyAllocation | requirements management | person-day split for a fixed budget and input revision; never edits the raw facts |
| SyncIntent / SyncReceipt | requirements management | target value, remote prior value, remote record ID, read-back result, through the provider's tools |

- A successful local write proves only that the record is saved, not that the platform was updated.
- The coordinator reads unprocessed results phase by phase and moves on; the two skills do not message each other.
- Status validity and semantic judgement still need the skill, the source and verification evidence; records don't replace them.
- A requirement discussion the user authorised may record a local work session even if it involves no development and no platform write. External read-only is not the same as "no local time record".

## Phase sync and write-back

- Before implementation, read the whole requirement and all linked tasks, including done ones. Reuse the same TaskPlan and add only what is missing; split into independently acceptable results.
- When work actually starts, set the task in progress. Read the project's field metadata before filling actual start/end; planned begin/due fields never stand in for actual ones.
- At real progress, spec/MR checks and wrap-up, update the evidenced status and notes, dedupe the planned write, then read back links, owner, fields and status. Updating only loome records is not enough.
- Permission errors, critical business gaps or unknown results block the affected operation only. Do not impose extra design approval rounds.
- Each task is done by its own acceptance. It waits for merge, deploy or human confirmation only when its acceptance says so. Task done is not requirement closed.
- Engineering order stays: test deploy → acceptance (a person or loome, per the review gate in [stages.md](stages.md#review-gate-who-accepts)) → authorized merge to main → production. Formal specs and requirement docs are checked after implementation and before the MR is ready, by each repo's rules; confirm versions and linked records before delivery.
- After acceptance, sync who accepted (a person or the verifying agent), the date, the version and the scope the user explicitly confirmed. Check task coverage, remaining merge/release items and timesheets.
- A bare "verified OK" does not let you fill in per-scenario results that weren't stated. Test or staging passing never implies production is done and never triggers a release.
- Timesheet gaps are collected and filled later (below). Progress and acceptance write-back that is ready still goes ahead; report what was synced and what is pending separately.

## How work leaves time evidence

Agent time is the main basis (user decision, 2026-10-14). It covers discussion, research, analysis, design, development, debugging, testing, review and docs on a linked requirement. The requirements-management entry records too; recording does not wait for development.

Not counted: unrelated chat, waiting for the user, pauses, offline gaps. History is never reconstructed from chat time spans.

Sessions:

- Start a session when entering a task; close or pause it on switching task, waiting for the user or an explicit pause; end it at the end of the phase.
- Each `work_session` note has at least: event ID, person ID, task ID, iteration ID, binding revision, origin device ID, run ID, actor ID, `start`/`end` (machine-captured UTC, aware ISO 8601), `kind` (`discussion|research|design|development|debug|test|review|docs`), `source` (`agent|process|manual`), summary and `complete`. Display and settlement use the project's `reporting_timezone`.
- Sources differ in precision: process execution a script observed, agent-recorded phase boundaries, and actual work the user stated. Don't present them as equal. The model never invents start or end times from memory.
- Without a host hook, phase start/end does not prove continuous work. Unexplained gaps, sleep/resume, lost connection or abnormal interruption mark the session incomplete; it gets no automatic weight. A trusted checkpoint may keep the known part; recovery never adds the offline interval.
- Main and sub agents use the same task/iteration attribution. Overlapping intervals on the same requirement are unioned, never summed per agent. Sessions crossing midnight are split at the day boundary; daily figures keep source event IDs so re-summarising never double counts.
- Time is a weight between requirements, not a measure of personal effort. The daily person-day total is a separate input. Work done outside the agent may be added from facts the user states. Without enough basis, list the days and fill them together; ten observed minutes never become one person-day.

Adjustments (`note_type: adjustment`):

- Keep the original record, the operator, the reason, the date/work item affected and the revision.
- Distinguish: add duration, replace duration, fix an allocation, change the daily budget. "Add 0.2" never means "set total to 0.2".
- Editing an allocation before sync fixes that item by default; later recomputation keeps it until the user unfixes it. Fixed items come first; the rest share the remainder. If fixed items exceed the budget, ask for a correction; never enlarge the budget.
- For `summary`, a manual duration event is `{event_id, person_id, requirement_id, record_type: manual_duration, mode: add|replace, duration_seconds, date, replaces: [event_id…]}`.

Shared work has three explicit attributions (`attribution` on the session): `independent` (its own shared task, linked to the requirements it benefits), `equal` (split across named tasks) or `current` (the task being handled). Save the mode, targets and shares. No implicit default: unattributed shared work is collected for a choice. A shared task is not spread again across requirements; an equal split conserves the total. Dedupe by source event before attributing.

## Daily settlement

- One budget per person + date + timezone, across all projects and repos.
- A settlement snapshot fixes: the budget and its source, the set of requirements, the work-record revisions and summary hash, the allocation method version and the precision. The same snapshot gives the same result.
- `allocate` splits the budget by weight: fixed manual items first, the remainder by weight with largest-remainder rounding and stable ID tie order. Allocations + unallocated = budget. Zero weight, unlinked or poorly covered days stay unallocated; never average or fill. Rounding differences are handled once.
- The same work is never written to both a parent requirement and a child task.
- Late records, a budget correction or a re-attribution make the old allocation stale: write a new allocation version and its diff; old allocations and receipts stay.
  - Unchanged automatically managed items may be updated after checks, within authorised rules.
  - Items a human filled or confirmed, historical re-attribution, scope changes or unknown attribution: show the diff and clarify; never overwrite silently.
- Before any write, check the platform unit, person, object and remote prior value.
- Several requirements are never one remote transaction. Keep a receipt per item; a partial run stays `partially_confirmed`. On resume, read back unknown items first, then do the rest. A new allocation never jumps ahead of an unresolved earlier write.
- Rerunning a day updates the same remote record, never appends a whole day again. Outside additions that can be told apart are kept; unexplained attribution changes become `conflict`.
- When the budget and scope are clear, proceed automatically without asking per item; gaps are handled together.

## Multi-device contributions and delta sync

- Each contribution keeps its origin device ID, immutable event IDs, allocation version and last confirmed contribution.
- Each write keeps the operation ID, target work item/person/date, remote record ID, values before and after, and read-back evidence.
- Merging from another device never regenerates event IDs and must bring its receipts. A historical contribution without a receipt is not assumed unsynced.

Delta math, within the shared daily budget and known contributions:

```
delta  = approved contribution − last confirmed synced value of the same contribution
target = current remote value + delta (converted to platform units)
```

The delta may be negative, but only to correct an allocation traceable to this contribution.

Worked example:

| Step | Remote | Approved | Last confirmed | Delta | Write |
| --- | --- | --- | --- | --- | --- |
| first sync | 0.4 | 0.2 (unsynced, within budget) | 0 | +0.2 | 0.6 |
| rerun after receipt | 0.6 | 0.2 | 0.2 | 0 | none (`noop`) |
| contribution corrected | 0.6 | 0.15 | 0.2 | −0.05 | 0.55 |

Never subtract the remote total of all contributions from this device's daily total.

- If the whole day (1 person-day) is already allocated, late work is merged into the inputs and the day is re-allocated, giving positive and negative deltas per item. Never just add on to reach 1.2. Two devices each producing 1 person-day is invalid.
- Settlement gathers known device contributions and manual records. If the input scope is incomplete, keep a draft; never claim the whole day is settled.
- `prepare-sync` takes one approved contribution per call. `allocation` carries `operation_id`, `contribution_id`, `contribution_revision`, `person_id`, `date`, `external_ref`, `amount` (person-days), `budget_checked`, `write_authority` and `capability` (`unit`, `hours_per_day`, `verified`, `write_level`, `actual_rollup`, `side_effects_verified`). `remote_snapshot` is `{record_id, amount (platform units), external_ref, person_id, date}`; no remote record means zero. `previous_receipt` has the same identity, `contribution_id`, `amount`, `status`, `operation_id`. Unknown or conflict, identity mismatch or a changed known baseline block it. A known outside addition can be reconciled with `allocation.remote_reconciliation = {previous_target, current_total, evidence}`, matching the prior receipt and a fresh remote snapshot. The intent never contains estimates or remaining effort.
- `budget_checked` and `write_authority` are attested facts. The pure function does not prove them.

Single writer:

- When the provider has no atomic increment or conditional write (see the provider adapter's timesheet notes), use an explicit single write authority: many devices may record, but one coordinator submits a person's daily allocation and its remote rows, serially.
- A local store lock is not a cross-device lock. Without confirmed write authority, only prepare the pending sync.
- This cannot prevent lost updates when another client edits at the same time; say so.

Timeouts and unknown results:

- Save the intent as `unknown` before dispatch. Confirm only with the write result and a read-back; matching values alone don't prove this operation landed.
- A searchable remote operation marker may be checked with the local receipt only once the adapter verified it works, and must keep existing human notes. Don't assume a memo field is a permanent log.
- If the marker is unavailable, the receipt is lost or the result stays unclear, stop automatic retry for that item, show the diff, and continue once resolved.
- Independent collection doesn't require moving the whole store. Taking over old contributions or settlement writes requires their sources, allocations and receipts.

## Platform timesheet capability record

Per provider + instance + workspace, record what was verified:

- unit and precision; hour/person-day conversion;
- the level written to (requirement or task);
- whether actual time rolls up from child to parent, and whether queries include rolled-up items;
- side effects on remaining effort, progress or status;
- the date checked, the evidence, and `unknown` or `verified`.

Rules:

- Unknown is never false and is never inherited from another workspace.
- Estimate inheritance does not prove actual rollup or report dedup; verify detail rows, parent totals and report rules separately.
- Pick one level and write only there; never write both parent and child. Don't claim the platform rolls up when that is unverified.
- Not filling remaining effort doesn't mean the platform has no side effects. Verify them before the first real write. Don't test them with real writes during setup; use read-only research and synthetic tests.
- Don't default to 8 hours per day. Never fill planned, estimated or remaining effort automatically. Never overwrite someone else's record.

Provider facts (record rules, units, rollup) live in the provider's adapter, for example `adapters/<tool>/timesheet/`.

## Acceptance checklist

1. After a title change, a new session or rebinding a checkout, work records still point to the same internal IDs; same-named requirements in different projects don't mix.
2. A repeated event isn't counted twice; same ID with different content is a conflict; a stale `--expect-rev` cannot overwrite newer state.
3. After re-parenting a task, old sessions keep their old attribution; a remote deletion or permission error creates no replacement.
4. Two worktrees or sessions read the same records through `loome data`; settlement survives removing a worktree.
5. Parallel, cross-day, half-day, unattributed and zero-weight inputs never inflate the daily budget.
6. A record added after settlement marks the old allocation stale; recomputation is traceable; the remote record is updated only after checks.
7. After a tool timeout, partial success, a manual remote edit or a local crash, recovery never blindly creates duplicates.
8. A schema mismatch refuses to write; an upgrade backs up state and tests migration, and a failure never recreates an empty store as if it worked.
9. Discussion alone leaves local time; manual additions don't change the original facts; fixed allocations survive recomputation; overflow never silently grows the budget.
10. All three shared-work attributions conserve time; merged devices dedupe; a rerun delta is zero; negative corrections and re-allocation after a full day are correct.
11. Without write authority, with an unknown operation result, or with unverified units or rollup, sync is never reported as successful; a simulated concurrent overwrite is recognised as unsupported.

## Limits users should know

- The daily budget, platform unit, hour/person-day rate and work not seen by the agent still need facts. Once set, rules are reused, not asked again. Verify them together before the first real write.
- Renaming or moving a folder is a locator update. Moving historical work to another requirement is a business change that affects timesheets; the two are handled differently.
- Local records plus one coordinator don't give exactly-once remote writes when other clients write at the same time. Version 1 supports multi-device collection with serial delta submission.
- Background settlement outside a session is out of scope (`policies.background_settlement`).
- Spec and acceptance checks apply inside this workflow; they are not a new CI gate.
