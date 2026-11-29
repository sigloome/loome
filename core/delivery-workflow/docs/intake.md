# Intake

The step before development: record requests from bots, chats, task platforms and people, then decide by rule or by a person whether to do them and at what priority. Accepted items lead to iterations in the development workflow. The [`triaging-intake`](../../skills/triaging-intake/SKILL.md) skill runs it.

## Sources

| Source | Practice borrowed |
| --- | --- |
| Linear Triage | items from outside channels land in a separate inbox; the outcomes are accept, decline, mark duplicate, snooze; rules may handle some automatically |
| Upstream (discovery) Kanban | items before the commitment point can be dropped at any time; only past it is work to deliver |
| GTD inbox | collect everything first; processing asks only "is action needed, and what is next"; collecting and deciding are separate |

## States

```
new ──┬─ accept ─────> accepted ── start ──> linked (led to one or more iterations)
      │                  │ ↺ accept (new priority)        ↺ start (another iteration)
      │                  └─ defer ──┐
      ├─ needs_info ─> needs_info ──┤── (decide again) ──> accepted / deferred / declined / duplicate
      ├─ defer ──────> deferred <───┘
      ├─ decline ────> declined
      └─ duplicate ──> duplicate (points to the kept intake item or work item; never itself)
```

- `accepted` is the commitment point: it will be done, has a priority, and waits to start. Only accepted items can `start`.
- Declining, deferring, asking for information and marking duplicates are human decisions. Rules may only accept; items no rule accepts stay `new`.
- `needs_info` records who it waits on (`waiting_on`) and, optionally, when to look again (`revisit_at`).
- Declining, deferring and marking duplicate need a reason.
- A bug is accepted only with a reproduction on record (`repro`); see [bug-workflow.md](bug-workflow.md). A rule that matches a bug without one is kept as `rule_match` and applied when `intake repro` records it.
- After `linked`, progress lives on the iteration and the task platform. The intake item keeps only `work_items` and a `led_to` link to each iteration.
- Items imported from the workspace with `started` read as `linked`.

## Fields

| Field | Meaning |
| --- | --- |
| `source` + `ref` | the channel and a stable ID within it (message ID, task number, platform entity ID). Core sources: `bot`, `chat`, `manual`, `other`; adapters add their own (`adapters/<tool>/intake/channel.json`). The same source and ref is the same item: collecting it again only adds a `seen` entry |
| `title`, `summary` | the requester's own words, summarized; no inference. Long text: only the necessary part |
| `requester`, `assignee` | usernames (by project convention). `requester` raised or assigned it; `assignee` should handle it, possibly someone other than the owner (the item then tracks their side). Take only identities the channel gives (sender account, platform owner) or, for `assignee` only, someone the owner names in the session. Never infer from the message text; leave empty when unsure. `edit --assignee` can change it but not clear it |
| `kind` | `bug`, `feature`, `improvement`, `chore`. Pure questions are answered, not recorded |
| `repos` | the logical repos or sub-projects it touches, several allowed (`--repo`). The record's `project` is the project slug from the config |
| `priority` | see below; a suggested value may be given when collecting; a channel's own priority is converted by the collector |
| `links` | the original message, platform page or other links to check it |
| `received_at` | when it was raised in the channel (send time, platform creation time), not when collected; collection time only if the channel has none |
| `due` | the time the requester or platform expects it done; empty if none. Never estimate it for them |
| `created_at`, `decided_at`, `linked_at` | written by the tool. Every change also goes into `history` (time, who, state, reason) |
| `revisit_at` | review time for `deferred` and `needs_info`; `list` marks past ones `overdue`; cleared when the item leaves that state |
| `repro` | the reproduction for a bug: script or failing test, and the environment |
| `work_items` | the iterations it led to |

Times are stored as ISO 8601 in the machine's local time zone so they sort. A date alone means local midnight, or 23:59:59 for `due`.

Items are private records: they stay on this machine, and export and merge leave them out. They hold chat text and personal data; never copy them into committed files.

## Priority

| Level | Meaning | Expected start |
| --- | --- | --- |
| P0 | production outage, blocked use or wrong data | today, interrupting current work |
| P1 | a commitment of the current iteration, or a problem for many people | within the iteration |
| P2 | a regular improvement or one person's request | in the queue, in order |
| P3 | valuable but not urgent | when there is time; reviewed periodically if it sits |

Within a level, earlier `due` first, then earlier `received_at`. Compare impact (how many people, how often) and cost (estimated person-days) only when needed; no scoring formula.

## Rules

The project gives a JSON rules file (config `paths.intake_rules`). Rules are tried in order on `add` and `apply-rules`; the first match wins.

```json
{
  "schema_version": 1,
  "owner": "<username>",
  "default_priority": "P2",
  "rules": [
    {"id": "owner-bug", "when": {"requester": ["$owner"], "kind": ["bug"]},
     "then": {"priority": "P1", "auto_start": true}}
  ]
}
```

- `when` keys: `source`, `requester`, `assignee`, `kind`, `project` (matches the item's `repos`; the name is kept so workspace rule files work unchanged), and `text_any` (title or summary contains any keyword, case-insensitive). Each value is a non-empty list of strings; one match in a list is enough; `$owner` means `owner`. `when` can't be empty; unknown keys are errors. All keys must match.
- `then`: `priority` (if omitted, keep the item's suggested value, else `default_priority`) and `auto_start` (start without asking once accepted). A match accepts the item, with `rule:<id>` as the decider.
- Rules cover only what fields can decide. Anything that needs the content understood goes to a person.

## Into development

Accepted items are ordered by priority, `due` and `received_at`. When `auto_start` is set, or a person says to start:

1. Pick the requirement ID: the platform ID when there is a platform requirement, otherwise a short English name by project convention.
2. `intake start <item> --key <requirement id> --by <username>` creates an iteration (status `ready`, or `draft` with `--status draft` when the requirement doc is still to be written). It records in the iteration's `origin` the intake item, its source channel, priority and due time, who accepted it, when and why, and who started it when; links the item `led_to` the iteration; and creates the iteration's working folder. The requester, their words, refs and links stay on the private intake item: the iteration is a shared record, so follow the `led_to` link to read them. Use `--iteration <ref>` instead to link an existing iteration; run `start` again to lead the same item to another iteration.
3. Hand over to the project's development skill. Each item gets its own session or worktree; they never share a branch.

Intake never writes outside: no platform items, no replies to the requester, no changes to other people's work items. When one is needed, list it and ask, then follow the existing authorization.

## Tool

`delivery.py intake …` (see [the README](../README.md)) reads and writes intake records through `loome data`; never edit records by hand.

| Command | Notes |
| --- | --- |
| `add --source --ref --title [--summary --requester --assignee --kind --repo … --priority --link … --received-at --due --by]` | deduplicated by source and ref; rules run |
| `list [--status …] [--assignee …]` | open items (`new`, `needs_info`, `accepted`, `deferred`) by default, sorted as above; `overdue` marks a past `revisit_at` |
| `show <item>` | the full record; `<item>` is the user's number (`IN-<date>-<seq>`), the alias, or the ID. Outputs lead with `number` when the item has one: report that, and the alias only for an item without it |
| `decide <item> --decision accept\|defer\|decline\|duplicate\|needs_info --by <username> […]` | accept needs `--priority` (bugs also `--repro` unless recorded); defer, decline, duplicate need `--reason`; duplicate needs `--duplicate-of`; needs_info needs `--waiting-on`; `--revisit-at` goes with defer and needs_info; `--auto-start` and `--due` may be set |
| `edit <item> --by <who> [--title --kind --repo … --due --assignee --note --source-ref --review]` | changes only those fields. `--repo` replaces the list. `--note` is appended to the summary as "Added (<local time>, <source-ref>): …". Priority, decisions and work items don't change. With `--review`, an accepted, deferred or needs_info item goes back to `new`, `auto_start` and the earlier decision fields are cleared, and `history` records the old state and "reopened after edit"; a rule may accept it again on `apply-rules`. Bot edits use `--review`, except edits the owner makes in a direct chat. Declined, duplicate and linked items can't be edited |
| `repro <item> --evidence … --by <who>` | records a bug's reproduction and re-runs the rules |
| `start <item> --by <who> (--key <id> \| --iteration <ref>) [--title --status --external-ref …]` | see above |
| `apply-rules` | re-runs the rules over items still `new` |
