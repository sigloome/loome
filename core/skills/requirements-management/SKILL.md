---
name: requirements-management
description: Manages requirement and task queries, breakdown, linking, progress and daily person-day timesheets; for "我的未完成需求", "拆解并创建任务", "继续这个任务", "my open requirements", "break this down into tasks", "continue this task" and timesheet registration. Not for unrelated coding.
metadata:
  loome-kind: loome
---

# Requirements management

Manages work items and their external records. The provider comes from the project config (`delivery.entrypoints.requirements.provider` in `.loome/config/project.json`, shown by `delivery.py config`); no platform or person is a generic default. For a provider adapter read `<loome>/adapters/<provider>/requirements/provider.md` and the project's provider rules (`paths.requirements_provider_rules`). With no platform configured (`local`), use local records explicitly; never turn a permission failure into a silent local success.

`<loome>` is the install in use: `.loome` at the repo root when `.loome/install-ledger.json` exists there, otherwise `~/.loome`. The tool is `python3 -B <loome>/core/delivery-workflow/delivery.py`: records through `delivery.py data <loome data command> …` (see `core/store/README.md`), an iteration's tasks through `delivery.py tasks <iteration>`, pure computations through `delivery.py allocate | prepare-sync | summary`. Every command prints one JSON envelope. Run each call as one plain command with that full prefix (no `cd`, shell variables, functions, loops or pipes; one command per record written), so it matches loome's permission rules. To shorten a result use `--brief`, `--clip` and `--limit` on `data get` and `data q`.

## Records

- A requirement is a `work_item` record (`epic`/`feature`, `visibility: shared`); its tasks are child `work_item` records (`type: task`) with `parent` set to it. Look one up by its platform ID or short name: `delivery.py data get <id>` (the user's own numbers resolve; report records by `number` when present, not by alias) or `delivery.py data q --kind work_item --brief --text …`. List its tasks with `delivery.py tasks <work-item>` before adding any.
- Mirror platform objects on the records: `external_refs` (provider, workspace, entity type, ID, as the adapter defines).
- Break down a requirement into tasks once: `delivery.py data add work_item --type task --visibility shared --parent <parent work_item id> --title … --status ready --data '{"acceptance": …, "repos": […], "external_refs": […]}'`. `--parent` takes the parent work item's full ID (`wi-…`, from `get`), not its alias. Reuse existing tasks; add only what is missing.
- Update with `delivery.py data update <ref> --expect-rev <rev>`; on exit 3 read again and redo.
- Work sessions, adjustments, allocations, sync intents and receipts are private `note` records with a `note_type` (interaction protocol (`<loome>/core/delivery-workflow/docs/interaction-protocol.md`)).

## Use

Queries, analysis, breakdown and timesheets work on their own. Only when the user asks for engineering work does this skill hand the RequirementContext and the same TaskPlan to the configured development skill. Responsibilities, phase sync and daily settlement are in the interaction protocol. The two entry points never split tasks separately or start each other in a loop.

Read-only requests never create a store, tasks, timers or platform writes. Requirement discussion may record a local work session under existing authorization, kept apart from read-only external queries.

Only this skill's coordinator writes the platform through the current tools; subagents only report facts. A failed query is not zero results; a timed-out result is unknown until checked; don't guess and retry. Installing the skill authorizes no online writes. Never store credentials or raw sensitive business data.

Link requirements, tasks and people by the full external reference (provider, instance, workspace, entity) and stable internal IDs. Titles, branches and paths are never identity. Re-parenting writes a new task version; earlier work keeps its original link. When resuming, read reality and the saved receipts back; don't trust a chat summary alone.
