# Work items & intake (Scheme B)

> Under Scheme B (`D-94bb5020`), `intake`, `iteration`, and `task` are unified into the single `work_item` tree (`WI-`, 12 states, `visibility: private|shared`) plus an always-private `feedback` sidecar (`FB- --sources--> WI-`) for raw channel/chat provenance (`channel_origin`, `reports`, `prep`, `callbacks`, `rule_match`, `repro_attempt`, `attachments`). The CLI entrypoint is `delivery.py work-item …` (hard cut from `delivery.py intake …`).

The single queue before and during development: record incoming requests (from bots, chats, task platforms and people), personal to-dos, deferred items and follow-ups from finished work, then decide by rule or by a person whether to do them and at what priority. Ready items move to `in_progress` directly (`start`), spawn a child `work_item` under a `parent`, or finish directly as `done` (`complete`). The [`triaging-intake`](../../skills/triaging-intake/SKILL.md) skill runs it.

## Sources

| Source | Practice borrowed |
| --- | --- |
| Linear Triage | items from outside channels land in a separate inbox; the outcomes are accept, decline, mark duplicate, snooze; rules may handle some automatically |
| Upstream (discovery) Kanban | items before the commitment point can be dropped at any time; only past it is work to deliver |
| GTD inbox | collect everything first; processing asks only "is action needed, and what is next"; collecting and deciding are separate |

## States (unified 12-state `WORK_ITEM_STATES`)

```
intake ──┬─ accept ─────> ready ──┬─ start ────> in_progress ──> verifying ──> released ──> done
         │                  │     ├─ complete ─> done (small non-bug chore finished directly)
         │                  │     └─ defer ──┐
         ├─ needs_info ─> needs_info ────────┤── (decide again) ──> ready / deferred / declined / duplicate
         ├─ defer ──────> deferred <─────────┘
         ├─ decline ────> declined
         ├─ duplicate ──> duplicate (points to the kept WI- work item; never itself)
         ├─ cancel ─────> cancelled
         └─ archive ────> archived
```

- `ready` is the commitment point: the item will be done, has a priority, and waits to start or complete. Only `ready` items can `start` or `complete`.
- `done` is for small `ready` chores that do not warrant an `in_progress` run (`complete --by <who> --result <what was done>`). Bugs follow [bug-workflow.md](bug-workflow.md) and must `start` rather than completing directly.
- Declining, deferring, asking for information and marking duplicates are human decisions. Rules may only accept (moving `intake` → `ready`); items no rule accepts stay `intake`. The one exception: a bug whose automatic `repro` run finished without the fault appearing is declined with `reason_code: cannot_reproduce` ([Automatic reproduction](#automatic-reproduction)).
- `needs_info` records who it waits on (`waiting_on`) and, optionally, when to look again (`revisit_at`).
- Declining, deferring and marking duplicate need a reason.
- A bug is accepted only with a reproduction on record (`repro`); see [bug-workflow.md](bug-workflow.md). A rule that matches a bug without one is kept as `rule_match` on the linked private `feedback` sidecar and applied when `work-item repro` records it. The autopilot reproduces a bug before the owner is asked about it ([Automatic reproduction](#automatic-reproduction)).
- Once started (`in_progress`), progress lives on the `work_item` itself (and any child `work_item`s under `parent`). There is no separate `iteration` kind or `led_to` link; child work links back through `parent` (a `wi-<uuid>` ID).

## Fields

| Field | Meaning |
| --- | --- |
| `source` + `ref` | the channel and a stable ID within it (message ID, task number, platform entity ID). Core sources: `bot`, `chat`, `manual`, `telemetry`, `other`; adapters add their own (`adapters/<tool>/intake/channel.json`). The same source and ref is the same item: collecting it again only adds a `seen` entry |
| `title`, `summary` | the requester's own words, summarized; no inference. Long text: only the necessary part |
| `requester`, `assignee` | usernames (by project convention). `requester` raised or assigned it; `assignee` should handle it, possibly someone other than the owner (the item then tracks their side). Take only identities the channel gives (sender account, platform owner) or, for `assignee` only, someone the owner names in the session. Never infer from the message text; leave empty when unsure. `edit --assignee` can change it but not clear it |
| `type` | `epic`, `feature`, `bug`, `improvement`, `chore`, `task` (default `feature`). Pure questions are answered, not recorded |
| `visibility` | `private` or `shared`. `work-item add` defaults to `private` so rule auto-accept never silently publishes to the shared project repo (see [work-item-unified-contract.md](../../../docs/design/work-item-unified-contract.md) §2.2). Raw channel provenance lives on a linked private `feedback` (`FB-`) sidecar (`FB- --sources--> WI-`) so a `work_item` can be promoted to `shared` without leaking private history |
| `bucket` | `work` (default), `telemetry`, or `suggestion` |
| `parent` | optional parent `work_item` full ID (`wi-<uuid>`); forms the unified hierarchy (no cycles or self-parents) |
| `phase` | optional engineering delivery gate phase (`prototype`, `selected`, `prepared`, `planned`, `implementing`, `verified`, `mr_ready`, `test_deployed`, `accepted`, `merged`, `released`, `completed`) |
| `repos` | the logical repos or sub-projects it touches, several allowed (`--repo`). The record's `project` is the project slug from the config |
| `priority` | see below; a suggested value may be given when collecting; a channel's own priority is converted by the collector |
| `links` | the original message, platform page or other links to check it |
| `received_at` | when it was raised in the channel (send time, platform creation time), not when collected; collection time only if the channel has none |
| `due` | the time the requester or platform expects it done; empty if none. Never estimate it for them |
| `trigger` | a non-date condition that must hold before automatic pickup (for example "before 1.1.2 merges" or "once another teammate shares a project"). Set on `add`, `decide --decision defer` or `edit --trigger`; cleared with `edit --clear-trigger` or `decide --decision accept --clear-trigger`. Any open `trigger` keeps the item out of `--ready` and `next` |
| `created_at`, `decided_at`, `started_at`, `done_at` | written by the tool. Every change also goes into `history` (time, who, state, reason) |
| `revisit_at` | review time for `deferred` and `needs_info`; `list` marks past ones `overdue`; cleared when the item leaves that state |
| `repro` | the reproduction for a bug: script or failing test, and the environment (from the autopilot also `run_id`, `commit`) |
| `repro_attempt` | stored on the private `feedback` sidecar: how the bug's automatic repro run ended when it gave no reproduction: `outcome` (`not_reproduced`, `blocked`, `failed`), `code` (why it `failed`), `needs` (what a `blocked` run lacks), `evidence`, `environment`, `commit`, `run_id`, `at`, `by`; after an automatic decline also `reporters_not_told` (reporters other than the owner) and `announced_at` (when an overview named it). An earlier attempt is kept in `history` when the item is reopened, its run id in `repro_released` |
| `reason_code` | the structured reason of an automatic decline (`cannot_reproduce`) or stale suggestion archive (`stale_suggestion`) |
| `result` | recorded by `complete` when a small chore finishes directly as `done` |
| `prep` | stored on the private `feedback` sidecar by `prep-record`: `type` (`bug`, `feature`, `digest_only`), `summary` (≤300 characters), `confidence`, `path` (details file, relative to the state root and under `research/work-items/`, for example `research/work-items/<ref>/prep.md`; available where that file exists, `host` only says where it was written), `commits` (repo → HEAD short hash), `questions` (optional: at most 5 open questions for the owner, each at most 200 characters; shown in the HITL item and answered with `hitl answer --text`), `digest` (suggestions: `group`, `duplicate_of`, `attach_to`, `relates`, `derived_from`, `depends_on`, `blocks_release`, `warns_release`, `type`, `kind`, `priority`, `decision`, `reason`), plus `at`, `by`, `host` and `basis` set by the tool. `basis` is a content fingerprint (title, summary, type, repos, links, report count, `seen` count, regressions); a prep whose basis differs from the current one is `stale`. Status changes do not change the fingerprint |

Times are stored as ISO 8601: timezone-aware inputs normalize to UTC so machines in different time zones converge to identical hashes, while naive dates use the machine's local time zone (midnight, or 23:59:59 for `due`). Sorting and overdue checks compare parsed epochs.

Private `work_item` and `feedback` records stay out of project repos and sync across the user's machines (primary, bot host, secondary/cloud) through `records.loome.jsonl` in the private env repo (`loome sync --records-only`). Work item IDs created via `work-item add` are deterministic UUIDv5 values derived from `(project, source, ref)` with initial timestamps aligned to `--received-at` when provided, so offline collection on two machines converges cleanly. Raw unpromoted `telemetry` items stay machine-local unless promoted (`ready`/`in_progress`/`verifying`/`released`/`done`, `visibility: shared`, or `regressed_from`). Items in `bucket: "suggestion"` hold low-priority optional improvements/cleanups (default `type: improvement`, `priority: P3`, `visibility: private`, `auto_start: false`): they sync across the user's machines in the user part, are never auto-accepted by rules or picked up by `next`, stay isolated from default/`triage`/`prep`/`decide` views (inspect via `--view suggestions`), promote to `work` on `decide --decision accept`, and auto-archive via `archive-stale --bucket suggestion` or the autopilot's `suggestion_archive_ttl_days` (default `30` days, `null` disables). Reads auto-pull when stale (`sync.pull_ttl_seconds`, default 60s), writes auto-push (immediately in `bot`, debounced in `local`/`cloud`), `seen` metadata auto-merges without conflicts, and `work-item start` runs a live `pull -> start -> push` optimistic claim (returning exit 3 with `code: "claimed"` and `next_item` if another machine wins). Pass `work-item --no-sync` (or set `sync.intake_auto: false`) to disable automatic sync. Private `feedback` and `work_item` records hold chat text and personal data; never copy them into committed project files.

## Relationships

Every relationship uses the `work_item` (or `feedback` for `sources`) as the link source (`src`). Links touching any private record stay in the user's private export and never leak into the shared project repo.

| Link (`src -> dst`) | Targets | Meaning |
| --- | --- | --- |
| `sources` | `work_item` | `FB- -> WI-` (N:1): private channel/raw provenance sidecar for a work item |
| `duplicate_of` | `work_item` | created by `decide --decision duplicate`: closed as duplicate of target |
| `derived_from` | `work_item`, `decision` | lineage / provenance: split from another work item, follow-up or leftover, or spawned by a decision. Gives context without blocking |
| `depends_on` | `work_item` | readiness blocker: keeps the item out of `--ready` and `next` until the target resolves (`released` or `done`). Optionally paired with `unblock_delay` (`<int><m|h|d|w>`, e.g. `14d`): when all `depends_on` upstreams resolve, `_run_unblock` idempotently sets `revisit_at = anchor + unblock_delay` (anchor = latest upstream `released_at`, else `done_at`, `updated_at`, or `now`) and keeps the item out of `unblocked` / `--ready` until `now >= revisit_at`. Cancelled, declined or duplicate targets stay blocking until a person unlinks or declines the dependent item. Cycles are rejected |
| `blocks_release` | `work_item` | hard pre-release gate: while this work item is open (`intake`, `needs_info`, `ready`, `deferred`, `in_progress`, or `verifying`), `gate check` and `gate advance` block `released` and `completed`, and warn loudly at `merged`. Closed when `done`, `released`, `declined`, `duplicate`, `cancelled`, or `archived` |
| `warns_release` | `work_item` | soft pre-release reminder: while open, warns loudly at `merged`, `released` and `completed` without blocking exit 0 |
| `blocks_completion` | `work_item` | post-release completion blocker: does NOT block `merged` or `released` (emits a `WARN` reminder on `released`), and **blocks** `completed` while open. Closed only when `done`, `declined`, `duplicate`, `cancelled`, or `archived` |
| `relates` | `work_item`, `decision` | loose cross-reference with no scheduling effect |

An item never carries both `blocks_release` and `warns_release` to the same target: `work-item link <item> blocks_release|warns_release <target>` links the new relation first, then unlinks the opposite relation, marks that target confirmed in per-target `pre_release_modes` (`source: "explicit"`, `confirmed: true`), and reports `replaced_rel` when switched. Linking `blocks_release` to a work item onto itself is rejected as a self-deadlock. Unlinking removes that target's `pre_release_modes` entry and clears `pre_release_mode*` metadata once no pre-release links remain.

### Pre-release mode determination and confirmation

On `work-item add`:

- `--blocks-release <WI-ref>` (repeatable) and `--warns-release <WI-ref>` (repeatable) link explicitly with `pre_release_mode_source: "explicit"` and `pre_release_mode_confirmed: true`.
- `--pre-release <WI-ref>` (repeatable) takes `--pre-release-mode auto|hard|soft` (default `auto`):
  - `hard` / `soft` link explicitly (`confirmed: true`).
  - `auto` calls the deterministic structural classifier (`classify_pre_release_mode`): `P0`/`P1` priority (or unprioritized `bug`) defaults to `hard` (`blocks_release`); `P2`/`P3` (or unprioritized non-bug) defaults to `soft` (`warns_release`). Per `D-b2af464b`, code never enumerates natural-language keyword lists; semantic overrides (risky migrations/secrets vs observability/docs) are judged by the agent and user. The item records `pre_release_mode_source: "auto"`, `pre_release_mode_reason`, and `pre_release_mode_confirmed: false`, emits `pre_release_confirm` (`needs_confirmation: true`, `how_to_confirm`, `how_to_switch`) in `data`, and adds a warning to confirm or switch via `work-item link`.
- Passing `--trigger` without any pre-release link emits a non-breaking `pre_release_hint` in `data` and a warning so the agent can confirm hard vs soft mode and link the item to its target work item when it is a pre-release check.

## Priority and automatic pickup

| Level | Meaning | Expected start | With `auto_start` |
| --- | --- | --- | --- |
| P0 | production outage, blocked use or wrong data | today, interrupting current work | `immediate` |
| P1 | a commitment of the current release, or a problem for many people | within the release | `immediate` |
| P2 | a regular improvement or one person's request | in the queue, in order | `when_idle` |
| P3 | valuable but not urgent (including personal to-dos and cleanups) | when there is time; reviewed periodically if it sits | `when_idle` |

Within a level, earlier `due` first, then earlier `received_at`. Compare impact (how many people, how often) and cost (estimated person-days) only when needed; no scoring formula.

An item is **ready** (`list --ready`) when its status is `ready`, it has no open `trigger`, has no unresolved `depends_on`, (for bugs) has a `repro`, and (with `auto_start`) has no unanswered owner questions (see Owner questions first). `work-item next` returns the highest-priority ready item with `auto_start: true` (or `null` when none is ready), annotated with `mode` (`immediate` for P0/P1, `when_idle` for P2/P3) and any `derived_from` context. Items with `auto_start: false`, `intake`, `deferred`, an open `trigger` or an unresolved `depends_on` wait for a person.

## Rules

The project gives a JSON rules file (config `paths.intake_rules`). Rules are tried in order on `add` and `apply-rules`; the first match wins.

```json
{
  "schema_version": 1,
  "owner": "<username>",
  "default_priority": "P2",
  "trusted_requesters": ["$owner", "<trusted username>"],
  "rules": [
    {"id": "owner-bug", "when": {"requester": ["$owner"], "type": ["bug"]},
     "then": {"priority": "P1", "auto_start": true}},
    {"id": "trusted-requesters", "when": {"requester": ["$trusted_requesters"]},
     "then": {"auto_start": true}}
  ]
}
```

- Optional whitelist fields: `trusted_requesters` (list of non-empty strings, may include `$owner`; `[]` allowed) and `trusted_requesters_file` (non-empty path, relative to the rules file's directory or `~`-expanded, pointing to a regular non-symlink JSON file `{"schema_version": 1, "requesters": ["..."]}`). Both are merged in order without duplicates.
- `when` keys: `source`, `requester`, `assignee`, `type` (alias `kind`), `project` (matches the item's `repos`; the name is kept so workspace rule files work unchanged), and `text_any` (title or summary contains any keyword, case-insensitive). Each value is a non-empty list of strings; one match in a list is enough; outside `text_any`, `$owner` means `owner` and `$trusted_requesters` expands to the merged trusted requester list (also expanding `$owner` inside it, matching nothing when empty). `when` can't be empty; unknown keys are errors. All keys must match.
- `then`: `priority` (if omitted, keep the item's suggested value, else `default_priority`) and `auto_start` (start or run automatically once `ready`). A match moves an `intake` item to `ready`, with `rule:<id>` as the decider.
- Rules cover only what fields can decide. Anything that needs the content understood goes to a person.

### Automatic reproduction

Owner decisions 2026-12-03 (IN-530896d6) and 2026-12-10 (D-52037868, which revises D-ca8f1223): a bug is reproduced before anyone has to decide on it. The autopilot tick (when enabled and admitted) takes undecided `work` bugs without a `repro` that either a rule will accept and start once reproduced (`rule_match` with `auto_start: true`) or the owner confirmed with `decide --decision accept --queue-repro`, or whose question would otherwise go to the owner now (the rows of `--view decide`), or that were reopened for another attempt. Every listed repo (if any) must resolve to a checkout on this machine (D-06e43b52). They run after ready work, in the free background slots, ordered by priority (the match's, else the suggested one, else the item's) and then `received_at`.

- Each such bug gets **one** background run of task type `repro` (pools as for `implement`), in its own isolated workspace (remote-less clone(s) on `autopilot/repro-<item>` when targeting git repositories, else a plain workspace directory), with no `work-item start`. The attempt is recorded in `<state-root>/autopilot/repro-attempts.json` before the run row is made, and any repro row of the item also counts; the item is never tried again by the tick unless new information releases the attempt (below). While that file is unreadable no repro run starts.
- The run follows the "Reproduce" step of [bug-workflow.md](bug-workflow.md) and writes `.loome-repro.json` (one regular file of at most 16 KB) in the workspace root: `{"outcome": "reproduced"|"not_reproduced"|"blocked", "evidence": "…", "environment": "…", "needs": [{"kind": "access", "question": "…"}]}`. The evidence holds the script or test itself, because the workspace is removed. The run does not change the item; the tick records its result (`by: autopilot`).

| Result | Recorded as | What follows |
| --- | --- | --- |
| `reproduced` with evidence | `repro` | a stored rule match accepts the item; otherwise the next `push` asks the owner, with the evidence |
| the run finished, none of its requests was denied, and it says `not_reproduced` with what it tried | `repro_attempt.outcome: not_reproduced` | the item is declined with `reason_code: cannot_reproduce`, unless the item changed since the run started (new information or a person's decision; it then stays open and the owner is asked). No callback fires and no reporter is told |
| `blocked` with what it `needs` | `outcome: blocked` | the next `push` asks the owner, saying what is missing |
| anything else: a crash, a timeout, used-up quota attempts, a denied request, no valid or clear result | `outcome: failed` with a `code` (the run's error code, `denied`, `no_result` or `unclear`) | the next `push` asks the owner, saying why |

- Any result that leaves an item open whose question does not go to the owner (another person's item a rule matched) and a result that could not be recorded open one `triage_decision` notice. A result that could not be recorded stays on the run, and later ticks record it. An attempt without any result on the item (made before results were kept, or its run is gone) is recorded as `failed`.
- **Auto-declined bugs**: `work-item list --reason-code cannot_reproduce` lists them all, each with `repro_attempt` and `reopen` (the command to reopen it). The first overview after a decline names the new ones and the total; `status` carries the same rows as `work_items.auto_declined`.
- **Another attempt**: `work-item edit <item> --review --note "<new information>" --by <who>` reopens an auto-declined bug as `intake`, or releases the used attempt of an open one, and allows exactly one more run (`run retry` of a recorded repro run is refused). It starts without waiting for the item to be processed again; the question follows after processing.
- The clone is removed either way, denied requests are raised as for any run, and a handled repro row no longer holds the item, so it starts once it is ready.

## Into development (or direct completion)

**Owner questions first** (D-45bb8c5c). A `ready` item with `auto_start` whose `prep` has `questions` and no digest decision is not ready for pickup until a person decides it after that prep; a rule that accepts it answers nothing. It shows `questions_open`, is listed by `--view decide` and goes to the owner with `work-item push`. Accepting it there needs the answers (`hitl answer <H-id> accept --text "<answers>"`, or `work-item decide … --decision accept --priority <P> --reason "<answers>"`); they are passed to the run. Deferring works as usual. An item that was not processed yet has no known questions and starts as before.

`ready` items are ordered by priority, `due` and `received_at`. When `auto_start` is set and the item is ready (`work-item next`), or a person says to work on it:

- **Small non-bug chore (no full run needed):** do the bounded change (keeping normal safety rules and review/approval for irreversible or external effects) and record completion with `work-item complete <item> --by <who> --result "<what was done and evidence/commit>"`.
- **Feature, bug, or multi-step work:**
  1. Pick the requirement key if needed (platform ID when present, otherwise a short English name by project convention).
  2. `work-item start <item> --by <username> [--key <id>]` moves the `work_item` to `in_progress` (and writes its `started_at` and working metadata). Use `--parent <WI-ref>` or child creation when breaking work down into a tree. The output carries `prep_state` and `prep_path` (the details file under `research/work-items/`); when the `prep` was written on another host or the file is gone, `prep_path` is `null` and `prep_note` says where the details are and that they can be regenerated locally. The private `prep` content stays on the linked `feedback` sidecar and is never copied into a shared `work_item`.
  3. Hand over to the project's development skill. Each item gets its own session or worktree; they never share a branch.

`work-item` never writes outside: no platform items, no replies to the requester, no changes to other people's work items. When one is needed, list it and ask, then follow the existing authorization.

## Processing

Before triage, an agent can digest and preprocess owner-related items: `list --view prep` selects them (requester or assignee is the rules `owner`, or a `manual` item without requester; states `intake`, `needs_info` and not-yet-started `ready`; no open `trigger` or unresolved `depends_on`; `prep` missing or stale), and `prep-record` stores the result on the linked private `feedback` sidecar as suggestions only. Nothing is applied until a person confirms the triage batch. The procedure, subagent prompts and batch format are in [`skills/triaging-intake/processing.md`](../../skills/triaging-intake/processing.md).

Processed items then reach the owner for a decision:

- `list --view decide` lists owner-related `intake` or `needs_info` work items whose `prep` is fresh, and `ready` ones that wait for the owner's answers (Owner questions first). Items decided (or reopened) after their latest `prep-record` leave the view; a `needs_info` item returns only after it is processed again. Each brief adds `prep`: `{"summary", "digest": {"decision", "priority", "reason"}, "questions": [...], "detail": <absolute path of the prep details file when it is on this host> | null, "pushed": {"at", "hitl_id", "current"} | null}`, where `current` is true when that HITL item is still open and still matches (see `push`). It also adds `offer`, what the owner can decide right now: `{"choices": [...], "recommended": <decision> | null, "blocked": {<decision>: <code>}, "inputs": {<decision>: ["priority"|"reason"]}}` (`inputs`: what the answer must bring along because the suggestion lacks it), and for a bug `repro`: `{"state": "recorded"|"waiting"|"not_attempted"|"not_reproduced"|"blocked"|"failed", "code", "needs", "evidence", "environment", "commit", "run_id", "at"}`. `prep.digest` stays the stored suggestion, also when it is blocked.
- `offer` and the commands share one check (`work_items.blocked_code`). Codes: `state` (the item's state does not allow it), `needs_repro` (a bug without a reproduction), `no_one_to_ask` (`needs_info` without a requester or `waiting_on`), `no_duplicate_target`, `duplicate_target_closed`. A refused command carries the code as `blocked` in its error.
- A bug still waiting for its [automatic reproduction](#automatic-reproduction) is left out of the view (a warning names it) and is not pushed. When this machine's autopilot cannot take it, it is asked about with `repro.state: not_attempted` and a `code`: `autopilot_off` (also without a background slot), `autopilot_stopped` (no tick for a day), `repo_not_resolvable` or `attempts_unreadable`. The bug keeps waiting, without a message to the owner, while ticks run but do not reach it: admission stays closed, no slot gets free, or the tick serves another project on the same state root. `push --dry-run` lists such bugs as `held`.
- `push --by <who> [--dry-run]` puts every pending item (the `--view decide` rows) into the HITL queue (`core/handoff/hitl.py`). Each pending item has exactly one open HITL item (`triage_decision`, origin `{"kind": "record", "record_kind": "work_item", "ref": <work_item id>, "basis": <prep.basis>, "prep_hash": <hash of the prep content>, "blocked", "inputs", "repro": <state:code:run id, for a bug>}`, title "<number or alias> <title>", body with the suggestion, reason, `prep.summary` and the numbered `prep.questions` under "待你回答" (followed by "回答问题：直接回复「<number or alias> 1. …」"), the state of a bug's reproduction and why a missing choice cannot be taken, choices and recommended = the row's `offer`, and `quick_replies`: one per choice labelled with the decision (the suggested one with its priority and "（建议）") whose text is "<number or alias> <decision label>", then "💬 展开说说" with the text "<number or alias> 展开说说", which a chat outlet offers as one-tap replies to the bot): an open one with the same basis, `prep_hash`, choices, recommendation and reproduction state is kept (so a prep recorded again with different content, for example new questions, or a choice that has become possible or impossible, is pushed again), any other is closed as `superseded` and a new one is opened and queued. The open question of a bug that now waits for its reproduction is closed as `superseded` too. Every non-dry run with at least one pending item or one newly auto-declined bug also opens one overview item (title "待决定工作项：N 条"; a line with the count and refs of bugs declined as not reproducible since the last delivered overview, one with the bugs waiting for their reproduction, and one line per pending item: number or alias, title, suggestion, whether or not it was pushed before; when any item has a suggested decision that works now, one quick reply "✅ 全部按建议（N 条）" whose text is "全部按建议：<those items' numbers or aliases>"), queues it, and flushes the queue so everything goes out together; it closes as `notice` once every configured outlet took it (at once when the policy holds or drops it). Outlets, the owner route, redaction, the allowlist and once-per-item delivery are the HITL loop's. The HITL item body includes `prep.summary` (owner-only, G1-redacted before it leaves). Each pending item gets `prep.pushed` = `{at, hitl_id, basis}` (history event `prep_pushed`), written only when the HITL id or basis changed. The overview item has origin `{"kind": "notice", "record_kind": "work_item"}`; when an outlet fails (for example inside a sandbox) it stays open and queued, the next `hitl flush` or autopilot tick outside the sandbox sends it, and one still open at the next push is closed first. An open HITL item whose work item is no longer pending (decided or reopened elsewhere) is closed as `resolved`. Nothing pending prints `pushed: 0`, `reason: nothing_due` and opens, flushes and sends nothing. Output: `pending`, `pushed`, `opened`, `kept`, `superseded`, `closed`, `held`, `auto_declined`, `overview`, `flushed`, `items`, `message`. `--dry-run` shows `items` with `action` (`open`, `keep`, `supersede`) and the overview text, and writes nothing. Schedule `push` on one host only: the HITL store is machine-local.
- The owner answers with `delivery.py hitl answer <H-id> <accept|defer|decline|duplicate|needs_info> --by <who> [--priority P0..P3] [--reason …] [--text …]`. For a work item the application is validated first with `prep-apply --dry-run` semantics (the answer is the decision; priority is `--priority` or the digest's for `accept`; reason is `--reason`, else `--text`, else the digest's when the answer is the suggested decision; `needs_info` waits on the requester, else the item's `waiting_on`; `duplicate` needs the digest's kept item; the item's `prep.basis` must still equal the HITL item's basis and, when the HITL item has a `prep_hash`, its prep content must still match it, otherwise error `stale`). When any check fails the HITL item stays open and nothing is written. Otherwise the HITL item is closed, with the effective priority and reason stored as `answer_meta`, and `prep-apply` is run (its callbacks fire as for the `prep-apply` command); the output carries `item`, `dispatch` (with `meta`), `work_item` (the applied result) and `warnings`. An identical re-answer of a closed item applies the recorded answer again when the work item still waits for it (same `prep.basis`, not decided since), otherwise `work_item` is null; a different `--priority` or `--reason` is a `usage` error. Answers to the item's `questions` go in `--text`, which is stored on the HITL item and, without `--reason`, becomes the decision's reason in the item history; an owner who cannot decide yet answers `needs_info`. `--rules` selects the rules file as in the other `work-item` commands. Answers to other HITL items are unchanged.
- `prep-apply <item> --by <who> [--decision … --priority … --reason …]` carries out the stored suggestion through the existing commands (for direct use in a session). It validates everything first (the decision is allowed from the item's state, priority, reason and `waiting_on` are present, a bug has its reproduction, counting a corrected type, and every reference resolves) and writes nothing if any check fails. Then it applies `link` for `relates`, `derived_from` and `depends_on` (links already present are no-ops), `attach-report` onto `attach_to` followed by `decide duplicate` (`duplicate_of` goes straight to `decide duplicate`), the decision, and last `edit --type` for a type correction (skipped when the decision closed the item). The owner's flags win over the suggestion (the suggestion's reason goes only with the suggested decision; a decision other than `duplicate` skips the duplicate target). `accept` needs a priority, `defer`, `decline` and `duplicate` a reason, and `needs_info` a reason and waits on the requester, else on the item's `waiting_on` (neither is a usage error); a bug without a reproduction is refused by `decide` as usual. A `ready` item gets no decision unless `--decision` is given. A `prep` that is missing or stale is refused with error code `stale` (exit 3) so the item is processed again first. A `prep_applied` history entry lists what was applied.

Configuration, in the project config under `delivery.intake_processor` (absent keys take these defaults; a wrong type or unknown key is a usage error):

```json
"intake_processor": {
  "push": {"times": ["09:30", "13:30"], "weekdays_only": true}
}
```

`times` and `weekdays_only` describe when the scheduled run pushes (the host task is built from them; `push` itself does not read the clock for them). Where the pushes go is the HITL loop's configuration (outlets in the autopilot config, the owner route in `delivery.hitl`).

## Tool

`delivery.py work-item …` (see [the README](../README.md)) reads and writes `work_item` (`WI-`) and linked private `feedback` (`FB-`) records through `loome data`; never edit records by hand. Note: `stops track --work-item <WI-ref>` and `worktree bind --work-item <WI-ref>` use the same unified reference.

| Command | Notes |
| --- | --- |
| `add --source --ref --title [--bucket work\|telemetry\|suggestion --channel-origin JSON --callback JSON … --input-id ID --summary --requester --assignee --type --repo … --priority --visibility private\|shared --parent WI-ref --link … --attachment <path> … --received-at --due --trigger --derived-from … --depends-on … --blocks-release … --warns-release … --pre-release … [--pre-release-mode auto\|hard\|soft] --by]` | deduplicated by source and ref; defaults `visibility: private` so rule auto-accept never silently publishes to `shared`; rules run (skipped for `suggestion`, which defaults to `P3`/`improvement`/`private`/`auto_start: false`); validates relationship targets and local media attachments before writing; `--pre-release` with `auto` emits `pre_release_confirm` and a confirmation warning |
| `list [--bucket work\|telemetry\|suggestion\|all] [--view triage\|ready\|waiting\|snoozed\|future\|telemetry\|suggestions\|archived\|prep\|decide] [--include-future] [--source …] [--status …] [--assignee …] [--repo …] [--ready] [--auto-start] [--reason-code cannot_reproduce\|stale_suggestion] [--pre-release <work_item>]` | defaults to immediately actionable open items in the `work` bucket (isolating `telemetry` noise, `suggestion` items, AND deferred/conditional/pre-release gated items — `trigger`/`triggers`, future `revisit_at`, unresolved `blocked_by`, and open `blocks_release`/`warns_release`/`pre_release_modes` — into `--view future`; `--view snoozed` covers deferred/gated items except plain `needs_info` waiting items which stay in `--view waiting` and `--view future`; `--view suggestions` lists open `suggestion` items; pass `--include-future` to include gated items in the default list), sorted by priority/due/received; `overdue` marks a past `revisit_at`; `blocked_by` lists unresolved `depends_on` targets; `gated`/`gating_reasons` mark active gates. `--pre-release <work_item>` lists all `blocks_release`/`warns_release` items for that work item with `mode`, `rel`, `open` and `confirmed`. `--view prep` and `--view decide` exclude gated/pre-release items |
| `list --view decide` | processed items waiting for the owner's decision; see "Processing" |
| `push --by <who> [--dry-run]` | open or keep one HITL item per pending item and send an overview; see "Processing" |
| `prep-apply <item> --by <who> [--decision … --priority … --reason …]` | apply the stored suggestion (and overrides); refuses a stale `prep`; see "Processing" |
| `prep-record <item> --data @<file>\|- --by <who>` | validates and stores the processor's result as `prep` on the linked private `feedback` sidecar (unknown keys rejected; `digest` references must exist; a `ready` item's digest carries no `decision` or `priority`). `at`, `by`, `host` and `basis` are set by the tool and any input values are ignored. Allowed for `intake`, `needs_info` and not-yet-started `ready` items; changes only `prep`, adds a `prep_recorded` history entry and never changes the state |
| `attach-report <item> --source --ref [--input-id --requester --display-name --channel-origin JSON --received-at --note --link … --attachment <path> … --by]` | idempotently attaches an N:1 user report (and optional links/media) to an open or `in_progress` work item so multi-reporter callbacks can notify all reporters |
| `media list <item>` | returns stored `attachments` (with `exists_locally`), `attachments_dir`, and `links` for `<item>` |
| `media fetch <item>` | materializes all local and adapter-fetched remote issue/comment attachments into `<state-root>/attachments/<ref>/`, persists updated `local_path`s into the private `feedback` sidecar, and returns the manifest and warnings |
| `archive <item> --by <who> --reason <why>` | moves an open item to `archived` (reversible if a newer telemetry recurrence arrives) |
| `archive-stale [--bucket telemetry\|suggestion\|work\|all] [--days 30] [--dry-run] [--include-work --confirm]` | archives idle `intake` telemetry or open `suggestion` (`intake`, `needs_info`, `deferred`) items (`reason_code: stale_suggestion`); never archives `work` items unless both `--include-work` and `--confirm` are passed |
| `callback-add <item> --callback JSON [--by <who>]` | attaches or updates a declarative callback (`notify`, `loop`, `unblock`) on the linked private `feedback` sidecar |
| `next [--assignee …] [--repo …]` | top ready item with `auto_start: true` (or `null`), with `mode` (`immediate` / `when_idle`) and `derived_from` refs |
| `show <item>` | the full record plus `derived_from`, `depends_on`, `relates`, `blocks_release`, `warns_release`, incoming `derived`/`dependents`, `blocked_by`, and (for `ready` items) `ready`. `<item>` is the user's number (when present), the alias (`WI-xxxxxxxx`), or the ID (`wi-…`) |
| `decide <item> --decision accept\|defer\|decline\|duplicate\|needs_info --by <username> […]` | accept needs `--priority` (bugs also `--repro` unless recorded, or `--queue-repro` to queue an un-reproduced `bug` for automatic repro-then-accept, reopen `needs_info`/`deferred` to `intake` while preserving `trigger` unless `--clear-trigger`, promote `telemetry`/`suggestion` to `work`, and not clear a prior `repro_attempt` — use `work-item edit --review --note` when new information warrants retrying); defer, decline, duplicate need `--reason`; duplicate needs `--duplicate-of`; needs_info needs `--waiting-on`; `--revisit-at` goes with defer and needs_info; `--trigger` goes with defer; `--auto-start` and `--due` may be set |
| `edit <item> --by <who> [--title --type --repo … --branch --due --assignee --trigger --clear-trigger --note --link … --attachment <path> … --source-ref --review]` | changes only those fields. `--repo` replaces the list; `--link` and `--attachment` merge unique URLs and validated local images/videos (also allowed on `in_progress`/`verifying` items). `--note` is appended to the summary as "Added (<local time>, <source-ref>): …". Priority, decisions and child work items don't change. With `--review`, a `ready`, `deferred` or `needs_info` item goes back to `intake`, `auto_start` and the earlier decision fields are cleared, and `history` records the old state and "reopened after edit"; a rule may accept it again on `apply-rules`. With `--review --note`, a bug declined as `cannot_reproduce` goes back to `intake` as well, and a bug whose repro attempt gave no reproduction gets one more (`repro_retry` in the output). Bot edits use `--review`, except edits the owner makes in a direct chat. `in_progress` and `verifying` items allow only metadata-only edits (`--repo`, `--branch`, `--note`, `--link`, `--attachment`, `--fixed-in`) without reopening. Other declined items, `duplicate`, `done`, `released`, `cancelled`, and `archived` items can't be edited (except `--fixed-in` alone) |
| `repro <item> --evidence … --by <who>` | records a bug's reproduction and re-runs the rules |
| `start <item> --by <who> [--key <id> \| --parent <WI-ref>] [--title --status --external-ref …]` | moves the `work_item` to `in_progress` (and writes `started_at`); see above |
| `complete <item> --by <who> --result …` | finishes a small `ready` non-bug item directly as `done` |
| `link\|unlink <item> derived_from\|depends_on\|relates\|blocks_release\|warns_release\|blocks_completion <target> [--unblock-delay <dur>]` | adds or removes a typed link from the work item (rejects self-links, wrong target kinds and `depends_on` cycles; linking `blocks_release`/`warns_release` auto-unlinks the opposite pre-release relation to the same target and confirms the mode; `--unblock-delay` with `depends_on` sets the post-resolve `revisit_at` delay) |
| `apply-rules` | re-runs the rules over items still in `intake` |
