---
name: triaging-intake
description: Use when collecting incoming requests from bots, chats or the task platform into the intake queue, recording a request, personal to-do, postponed work or follow-up ("记一下这个需求", "以后再做", "先记一下", "等…之后统一处理", "do this later", "收一下 bot/聊天/任务平台里的需求", "record this request"), checking pending or ready intake items ("看看 intake", "还有什么待办", "这个要不要做", "排一下优先级", "triage the intake"), processing the owner's open items before triage — digesting duplicates and links, investigating bugs and researching features ("处理一下 intake", "预处理 intake", "process the intake"), pulling the next ready auto-start item when an agent is free, starting development on accepted items, or completing small chores directly as done. Not for work already under development in an iteration.
metadata:
  loome-kind: loome
---

# Triaging intake

The single queue before development: incoming requests, personal to-dos, deferred work and follow-ups all live in `intake` (there is no separate `todo.md`). Read `<loome>/core/delivery-workflow/docs/intake.md` for states, fields, links, priorities and rules, and `<loome>/core/delivery-workflow/docs/bug-workflow.md` for bugs.

`<loome>` is the install in use: `.loome` at the repo root when `.loome/install-ledger.json` exists there, otherwise `~/.loome`. Run every read and write through `python3 -B <loome>/core/delivery-workflow/delivery.py intake …` as one plain command with that full prefix (no shell variables, functions or loops).

## Commands

- Prepare: `delivery.py config` (shows `paths.intake_rules`, `paths.intake_guide`, requirements workdir, data CLI and known sources). Read the project's intake guide and any adapter guide (`<loome>/adapters/<tool>/intake/README.md`).
- Collect: `delivery.py intake add --source <src> --ref <id> --title "…" [--summary … --requester … --assignee … --kind bug|feature|improvement|chore --repo … --priority P0..P3 --link … --received-at … --due … --trigger "…" --derived-from <ref> --depends-on <ref> --by <who>]`
- Query: `delivery.py intake list [--status …] [--assignee …] [--repo …] [--ready] [--auto-start]` and `delivery.py intake show <ref>`
- Relationships: `delivery.py intake link|unlink <item> derived_from|depends_on|relates <target>`
- Triage: `delivery.py intake decide <item> --decision accept|defer|decline|duplicate|needs_info --by <user> […]`, `edit`, `repro`, `apply-rules`
- Process (before triage; follow [processing.md](processing.md)): `delivery.py intake list --view prep` (owner-related open items whose `prep` is missing or stale), then `delivery.py intake prep-record <item> --data @<file> --by <who>` per item, then `delivery.py intake push --by <who>` (every owner decision and open question lives in the HITL queue) and the triage batch; confirmed answers go through `delivery.py hitl answer <H-id> <decision> --by <owner> [--text …]`. Pushed items awaiting a decision are `delivery.py intake list --view decide`.
- Pull when free: `delivery.py intake next [--assignee …] [--repo …]`
- Execute: `delivery.py intake start <item> --by <user> (--key <id> | --iteration <ref>)` (features, bugs, multi-step work) or `delivery.py intake complete <item> --by <user> --result "…"` (small accepted non-bug chores)

## Rubric

When: `C` collect, `P` process, `T` triage, `E` execute / idle pickup, `A` always.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| IN-1 | Every intake write and normal read goes through `delivery.py intake`; no intake record is edited by hand or written through `loome data` directly, and no separate `todo.md` is created or updated. Read-only reverse-link queries may use `delivery.py data q`. | A | Must-fix |
| IN-2 | Every item reported or written is named by its `number` (for example `IN-20261128-001`) when present, and by its `alias` only when it has no `number`. | A | Must-fix |
| IN-3 | Intake stays private and read-only toward external systems: no chat text or personal data is copied into committed files, and no replies, platform items or edits to other people's work are written without explicit user approval. | A | Must-fix |
| IN-4 | Collected items keep the requester's or user's own scope without widening or inference; `--source` and `--ref` identify the real channel (`manual` with `<YYYY-MM-DD>-<slug>` for in-session requests, to-dos and follow-ups); `--received-at` is when it was raised; `--requester` comes only from channel identity, never inferred from text; `--due` is passed only when given. | C | Must-fix |
| IN-5 | Lineage and prerequisites are recorded as links rather than buried in prose: follow-ups and split items link `derived_from` their parent intake, iteration, task or decision; blocked items link `depends_on` their prerequisite record; non-record conditions go in `--trigger` (and date snoozes in `--revisit-at`). | C, T | Must-fix |
| IN-6 | Parallel channel collection uses read-only subagents that only return candidates; the main session performs all `intake add` writes. Pure questions, discussions and things already solved on the spot are not collected. | C | Must-fix |
| IN-7 | Triage presents at most 4 open items per batch, each with: one-sentence summary, source, received/due/trigger/blockers, recommended decision and one-sentence reason. Overdue `revisit_at` items and newly unblocked items are surfaced. Decline, defer and duplicate carry `--reason`; duplicate names `--duplicate-of`; needs_info names `--waiting-on`. | T | Must-fix |
| IN-8 | Rules may only accept; declining, deferring, asking for info and marking duplicates are human decisions. A bug is accepted or started only with a recorded reproduction (`repro`). When the user replies "按你的建议" / "go with your recommendation", record each recommendation directly without re-asking. | T | Must-fix |
| IN-9 | Automatic execution uses `accepted` + `auto_start: true` (P0/P1 `immediate`, P2/P3 `when_idle`). Items with `auto_start: false`, open `trigger`, unresolved `depends_on`, or missing bug `repro` are never auto-picked; an unverified `trigger` is cleared (`edit --clear-trigger` or `decide --decision accept --clear-trigger`) only when the condition is confirmed. | T, E | Must-fix |
| IN-10 | When an agent is free and checks for work, it calls `intake next`, verifies `derived_from` context, and routes by size: features, bugs and multi-step work run `intake start` (in their own worktree/session) and hand over to `delivery.entrypoints.development.skill`; small accepted non-bug chores run within normal safety rules (no destructive or external actions without approval) and finish via `intake complete --by <who> --result "<evidence/commit>"`. | E | Must-fix |
| IN-11 | When an iteration reaches `released` or `done`, check incoming `depends_on` / `derived_from` intake items (via `intake list --ready` or `delivery.py data q --kind intake --linked <iteration>`) and surface newly unblocked follow-ups. | E | Suggestion |
| IN-12 | After editing `paths.intake_rules`, run `intake apply-rules` and report which `new` items matched. | T | Suggestion |
| IN-13 | Processing takes items only from `intake list --view prep` and stays suggestion-only and read-only: it runs no `decide`, `link`, `unlink`, `attach-report`, `repro`, `edit`, `start` or `complete`, changes no code, writes no failing tests and sends nothing outside; the only writes are `prep-record`, the detail files under `<state-root>/research/intake/`, and one `intake push` to the owner per run ([processing.md](processing.md) PR-9, PR-11). Suggestions are applied only after the owner confirms the triage batch (IN-8). The one exception is outside processing: the autopilot tick gives a `new` bug whose stored `rule_match` has `auto_start: true` one `repro` run, and records `intake repro` itself when that run reports a reproduction (delivery-workflow `docs/intake.md`, "Automatic reproduction"; owner decision 2026-12-03, IN-530896d6). | P | Must-fix |
| IN-14 | Processing digests before it preprocesses, following [processing.md](processing.md) PR-1..PR-4: every queued item is compared with all open work items and recent iterations; an item suggested as duplicate or attach-report, or of kind `chore`, gets no preprocessing subagent; `accepted` items get no decision or priority suggestion; a bug with a pending `rule_match` gets only suggested repro steps. | P | Must-fix |
| IN-15 | Preprocessing uses one read-only subagent per item (at most 3 at once) that returns its result to the main session, which alone writes detail files and `prep-record` (as IN-6). Each result follows the bug or feature template in [processing.md](processing.md) PR-5..PR-7, separates evidence from inference, and gives a confidence with its basis. | P | Must-fix |
| IN-16 | Processing output stays private: detail files only under `<state-root>/research/intake/<number or alias>/prep.md`, the `--data` file only under `<state-root>/tmp/`, and nothing from `prep` is copied into project repos, iteration records or messages to others (IN-3). | P | Must-fix |
| IN-17 | After processing, the triage batch (IN-7) adds per item its group, digest suggestions, `prep.summary` with confidence, and the detail path; items of one group are shown together. | P, T | Must-fix |
