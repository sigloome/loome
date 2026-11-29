---
name: triaging-intake
description: Use when collecting incoming requests from bots, chats or the task platform into the intake queue, recording a request someone just raised ("记一下这个需求", "收一下 bot/聊天/任务平台里的需求", "record this request"), deciding whether intake items get built and at what priority ("看看 intake", "这个要不要做", "排一下优先级", "triage the intake"), or starting development on accepted intake items. Not for postponed workspace maintenance or for work already under development.
metadata:
  loome-kind: loome
---

# Triaging intake

The step before development: collect requests, decide by rule or by a person, and lead accepted items to iterations. Read the intake convention (`<loome>/core/delivery-workflow/docs/intake.md`) first: states, fields, priorities, rules. Bugs also follow the bug workflow (`<loome>/core/delivery-workflow/docs/bug-workflow.md`).

`<loome>` is the install in use: `.loome` at the repo root when `.loome/install-ledger.json` exists there, otherwise `~/.loome`. The tool is `python3 -B <loome>/core/delivery-workflow/delivery.py intake …`; its output is one JSON envelope. Run each call as one plain command with that full prefix (no shell variables, functions or loops), so it matches loome's permission rules.

## Prepare

1. Run `delivery.py config`. It shows the project config (`.loome/config/project.json`) and its `paths`: the intake rules file, the intake guide, the requirements workdir, and the data CLI in use. Read the intake guide: which channels to read and how, and how to fill `received_at` and `due` for each. With no config, ask the user where the project config is or create it with them; the workdir must be git-ignored.
2. Name each item and work item by its `number` (for example `IN-20261128-001`) when the output has one, not by its alias; this includes the lists you report and any record you write. All reads and writes go through `delivery.py intake`. Never edit intake records by hand or through `loome data` directly.
3. For a channel provided by an adapter, read its guide: `<loome>/adapters/<tool>/intake/README.md` (for example the task platform or the chat tool the project uses).

## Collect

- The user mentions a request in the session: `add` it at once. `--source` is the real channel; `--ref` is a stable ID in that channel you can look up again.
- The user asks to "collect": read each channel the project lists, read only. Channels that don't depend on each other may go to subagents in parallel; subagents only report candidates and never write.
- Only collect requests that clearly need code or config changes. Questions, things already solved on the spot, and pure discussion are not collected. When unsure, collect it with the closest `--kind` and leave it to triage.
- `--title` and `--summary` summarize the requester's own words; add nothing inferred. `--requester` is only the identity the channel gives (sender account, platform field), never a self-description in the text; leave it empty when unsure, since auto-start rules depend on it. `--assignee` likewise comes from the channel's handler, or a person the owner names in the session. `list --assignee <username>` lists only items assigned to them; `edit --assignee` changes it. A suggested `--priority` is allowed; convert a channel's own priority as the project config says.
- Always pass `--received-at`: when it was raised in the channel, not when you collected it. Pass `--due` only when the requester or platform gave a date.
- The same `--source` + `--ref` never makes a second item. Same content from a different source: mark it `duplicate` at triage.

Rules run on `add`: a match accepts the item. A bug that matches waits for a reproduction (`rule_match` in the output). Other items stay `new`.

## Triage

1. `list` the open items.
2. Ask about at most 4 items at a time. For each give: the request in one sentence, source, received and due times, your recommended decision (accept with a priority / needs_info / defer / decline / duplicate) and one sentence why. Record the user's answer at once with `decide`, `--by` their username.
3. Decline, defer and duplicate need `--reason`. When deferring, ask for a review time and pass `--revisit-at`. Bring up items `list` marks `overdue`. A duplicate points to the kept item (`--duplicate-of`), which may also be an existing iteration or task.
4. A bug needs a reproduction before it can be accepted. Reproduce it from the report in a matching environment, then `repro <item> --evidence "<repro script or failing test; environment>" --by <you>` (rules then apply), or `decide … --decision accept --repro …`. If it doesn't reproduce: `decide … --decision needs_info --waiting-on <reporter>`; if it still doesn't, decline it as "cannot reproduce".
5. When the user says "按你的建议" / "go with your recommendation", record each recommendation as listed, without asking again.
6. When the user wants to change rules, edit the project's rules file and run `apply-rules`, and tell the user what changed.

## Start

Accepted items with `auto_start` start at once; for the others ask the user whether to start now. Several items: in `list` order (priority, then due, then received).

1. Pick the requirement ID by project convention (the platform ID when there is one, otherwise a short English name).
2. `start <item> --key <requirement id> --by <username>` creates the iteration (`--status draft` when the requirement doc still needs writing), records who accepted it, when and why, the priority, due time and start time on the iteration (the requester's words stay on the private intake item), links it, and creates the iteration's workdir. Use `--iteration <ref>` instead to attach the item to an existing iteration. Pass `--external-ref` for a platform requirement.
3. Hand over to the project's development skill (config `delivery.entrypoints.development.skill`). Each item gets its own session or worktree; this session does one.

## Boundaries

- Intake and triage never write outside: no platform items, no replies to requesters, no changes to other people's work items. When one is needed, list the content and ask the user, then act under the existing authorization.
- Items hold chat text and personal data. They stay private in the data store; never copy them into committed files.
- Rules may only accept. Declining, deferring, needs_info and duplicates are the user's decisions.
