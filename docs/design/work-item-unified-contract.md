# Unified Work Item Tree Contract (Scheme B)

> Decision: `D-94bb5020` · Tracked under: `IT-9e58ee79`
> Status: Frozen store & sync contract for Tracks 2–5 (Delivery CLI, Autopilot/Stops/Gates, Adapters/Skills, Workbench UI, and Hard-Cut Migration).

This document defines the exact store model, validation invariants, privacy/export boundary, link semantics, and CLI/JSON contract for Scheme B's hard-cut replacement of `intake` / `iteration` / `task` with a single hierarchical `work_item` record kind plus a private `feedback` sidecar.

---

## 1. Store Record Kinds (`core/store/model.py`)

`intake`, `iteration`, and `task` are removed from `KINDS`.

| `kind` | ID prefix | Alias | Privacy | Role |
| --- | --- | --- | --- | --- |
| `work_item` | `wi-` | `WI-xxxxxxxx` | Per-record (`data["visibility"]`) | Unified work unit (replaces `intake`, `iteration`, `task`) |
| `feedback` | `fb-` | `FB-xxxxxxxx` | Always private (`--user` only) | Private sidecar for raw chat/channel provenance, linked `sources -> WI-` |
| `decision` | `dec-` | `D-xxxxxxxx` | Shared | Unchanged (`applies_to -> WI-`) |
| `release` | `rel-` | `R-xxxxxxxx` | Shared | Unchanged (`ships_in`) |
| `research` | `res-` | `RS-xxxxxxxx` | Shared | Unchanged |
| `testrun` | `tr-` | `TR-xxxxxxxx` | Shared | Unchanged (`verifies -> WI-`) |
| `check` | `ck-` | `CK-xxxxxxxx` | Shared | Unchanged |
| `note` | `note-` | `N-xxxxxxxx` | Always private (`--user` only) | Unchanged |

`PRIVATE_KINDS = frozenset({"feedback", "note"})`.

---

## 2. `work_item` Schema & Invariants

### 2.1 Required & Enumerated Fields

| Field | Required | Allowed values | Default |
| --- | --- | --- | --- |
| `title` | Yes | Non-empty string | — |
| `type` | Normalized | `epic`, `feature`, `bug`, `improvement`, `chore`, `task` | `feature` |
| `status` | Normalized | `intake`, `needs_info`, `deferred`, `ready`, `in_progress`, `verifying`, `released`, `done`, `declined`, `duplicate`, `cancelled`, `archived` | `intake` |
| `visibility` | Normalized | `private`, `shared` | See §2.2 |
| `bucket` | Optional | `work`, `telemetry`, `suggestion` (`null` clears); `suggestion` holds low-priority optional improvements/cleanups (`type: improvement`, `priority: P3`, `visibility: private`, `auto_start: false`) | Omitted |
| `parent` | Optional | Full `work_item` ID (`wi-<uuid>`); `null` clears | Omitted |
| `phase` | Optional | Engineering 12-phase gate (`prototype`, `selected`, `prepared`, `planned`, `implementing`, `verified`, `mr_ready`, `test_deployed`, `accepted`, `merged`, `released`, `completed`) | Omitted |

Other preserved delivery/scheduling fields (validated as strings/lists where applicable, pass-through otherwise): `project`, `projects`, `repos`, `scopes`, `topics`, `legacy`, `stage`, `priority` (`P0..P3`), `auto_start`, `trigger`, `revisit_at`, `due`, `repro`, `workdir`, `review_gate`, `external_refs`, `acceptance`, `scope`, `sources_of_truth`, `designs`, `release`, `seen`, `seen_versions`, `updated_at`, `regressed_from`.

### 2.2 Exact `visibility` Default Rule

When `visibility` is omitted (or `null`) on `model.validate("work_item", data)`:

1. Default to **`"private"`** if **any** of the following hold:
   - `status` is in `PRIVATE_DEFAULT_WORK_ITEM_STATES = ("intake", "needs_info", "deferred", "declined", "duplicate")`;
   - `bucket` is in `("telemetry", "suggestion")`;
   - any key in `PRIVATE_ONLY_WORK_ITEM_FIELDS` is present (non-`null`).
2. Otherwise (i.e. `status` is in `("ready", "in_progress", "verifying", "released", "done", "cancelled", "archived")`, `bucket` is not in `("telemetry", "suggestion")`, and no private-only fields are present), default to **`"shared"`**.

**CLI default difference (`model.validate` vs `work_items.add`):** `model.validate()` (used directly by `loome data add work_item --status ready`) applies the rule above and defaults to `"shared"` for non-private-default statuses without `telemetry`/`suggestion` bucket or private-only fields. By contrast, `delivery.py work-item add` (`work_items.add()`) intentionally defaults `visibility` to `"private"` unconditionally (even when `--status ready` is passed) so rule auto-accept never silently publishes a work item to the shared project repo; `bucket="suggestion"` items are always forced to `"private"` on `work-item add`.

Because `visibility` is materialized into `data` on creation, subsequent `ops.update()` calls preserve the existing `visibility` unless the caller explicitly sets `visibility`. A private `work_item` created at `status="intake"` will **not** silently become `shared` when updated to `status="ready"` — promotion to `shared` is always explicit.

### 2.3 Private-Only Field Rejection & Version-History Rule

```python
PRIVATE_ONLY_WORK_ITEM_FIELDS = (
    "channel_origin",
    "reports",
    "prep",
    "callbacks",
    "rule_match",
    "repro_attempt",
)
```

1. **Validation (`model.validate`)**: If `visibility == "shared"`, any present (non-`null`) key in `PRIVATE_ONLY_WORK_ITEM_FIELDS` is **rejected** with `ModelError("invalid", ...)`. Passing `null` for a private-only key strips it before the check.
2. **Version-history immutability (`ops.update` / `ops.resolve_conflict`)**: Because `export --project` emits the full version DAG (version hashes bind `data`), a `work_item` whose **earlier version** contains any non-`null` `PRIVATE_ONLY_WORK_ITEM_FIELDS` key **cannot** be updated in place to `visibility="shared"`. `ops.update` and `ops.resolve_conflict` reject that transition with `ModelError("invalid", ...)`.
3. **Rule for Tracks 2–5**: Always store raw chat/channel provenance (`channel_origin`, `reports`, `prep`, `callbacks`, `rule_match`, `repro_attempt`, raw requester quotes) on a linked private `feedback` (`FB-`) record from creation time, so the `work_item` itself remains clean and can transition `private -> shared` in place without leaking history or breaking version hashes.

### 2.4 Parent Tree Invariants (`ops._check_parent`)

- Only `work_item` records may carry `parent`.
- `parent` must be a canonical `work_item` ID (`wi-<uuid>`) that already exists in the store with `kind == "work_item"`.
- Self-parenting (`A.parent == A`) and any cycle (`A -> B -> A`, `A -> B -> C -> A`) are rejected with `ModelError("invalid", ...)` on `add`, `update`, and `resolve_conflict`.
- A `private` `work_item` may reference a `shared` `work_item` as its `parent` (the `parent` field lives on the private child, which only exports under `--user`).

---

## 3. Private `feedback` Sidecar (`FB-`)

`feedback` (`fb-<uuid>`, alias `FB-xxxxxxxx`) is an always-private record kind (`kind in PRIVATE_KINDS`):

- **Required**: `title` (non-empty string).
- **Recommended fields**: `channel_origin`, `reports`, `prep`, `callbacks`, `rule_match`, `repro_attempt`, `requester`, `raw_text` / `summary`, `project`, `source`, `seen`, `seen_versions`, `updated_at`.
- **Link to `work_item`**: `FB- --sources--> WI-` (many-to-one: multiple feedback records from different chats or users can source one `WI-`).
- **Auto-merge**: Divergent heads on both `work_item` and `feedback` that differ only in additive keys (`seen`, `seen_versions`, `updated_at`) auto-merge deterministically during `ops.merge()`.

---

## 4. Link Relations & Link-Event Privacy

### 4.1 Relation Inventory

- **Retained**: `applies_to`, `verifies`, `derived_from`, `depends_on`, `blocks_release`, `warns_release`, `duplicate_of`, `relates`, `supersedes`, `revises`, `promotes`, `conflicts_with`, `ships_in`, `source`
- **Added**: `sources` (`FB- -> WI-`, N:1 private feedback provenance)
- **Retired**: `led_to` (replaced by merged `WI-` identity or `parent` tree)

### 4.2 Link-Event Privacy & Export Isolation

`model.is_private(kind_or_id, data=None) -> bool`:
- Always `True` for `feedback` and `note` (by kind name or ID prefix).
- For `work_item`: `False` **only** when `isinstance(data, dict)` and `data.get("visibility") == "shared"`; fails closed (`True`) when `visibility != "shared"` or `data` is omitted.
- Always `False` for `decision`, `release`, `research`, `testrun`, `check`, and external URLs.

Export & merge rules for `link_event` records:
1. **`export --project SLUG`** (`include_private=False`):
   - Emits a link event **only** when `e["src"]` is in the exported shared record set **and** neither `e["src"]` nor `e["dst"]` is private.
   - `FB- --sources--> shared WI-` is **never** exported under `--project`.
   - `private WI- --blocks_release--> shared WI-` is **never** exported under `--project`.
   - `shared D- --applies_to--> private WI-` is **never** exported under `--project`.
   - Cross-project links from an exported shared record to a shared `WI-` absent from a single-project store are preserved (the target ID is not present as private).
2. **`export --user`** (`include_private=True`):
   - Emits a link event when `e["src"]` is in the exported user set (e.g. `FB- --sources--> shared WI-` and `private WI- --blocks_release--> shared WI-` export under `--user`).
3. **`merge <src>`** (without `--include-private`):
   - Skips any record where `is_private(kind, data)` is `True` (counted in `skipped_private`).
   - Skips any link event whose `src` or `dst` is private in either `src` or `dst`.

---

## 5. Sync & Export Partitioning (`core/store/ops.py`, `install/loome_install/sync.py`)

### 5.1 Partition Function (`ops.part_of`)

| Record | `part_of` | Synced location |
| --- | --- | --- |
| `feedback`, `note` | `"user"` | `loome-env/records.loome.jsonl` (`export --user`) |
| `work_item` (`visibility="private"`) | `"user"` | `loome-env/records.loome.jsonl` (`export --user`), except raw unpromoted telemetry (§5.2) |
| Any record with no `project` / `projects` | `"user"` | `loome-env/records.loome.jsonl` (`export --user`) |
| `work_item` (`visibility="shared"`) with `project`/`projects` | `"project"` | `.loome/projects/<slug>/records.loome.jsonl` or `.loome/records.loome.jsonl` (`export --project <slug>`) |
| `decision`, `release`, `research`, `testrun`, `check` with `project`/`projects` | `"project"` | `.loome/projects/<slug>/records.loome.jsonl` or `.loome/records.loome.jsonl` (`export --project <slug>`) |

`loome data projects` returns only slugs named by records where `part_of == "project"` (private `work_item`s and `feedback` never register project slugs).

### 5.2 Telemetry Locality & `suggestion` Bucket Sync/Isolation (`ops.is_local_only_telemetry`)

```python
PROMOTED_WORK_ITEM_STATES = frozenset(("ready", "in_progress", "verifying", "released", "done"))
```

A `work_item` with `bucket == "telemetry"` (or legacy `source == "telemetry"`) and `visibility == "private"` stays machine-local (excluded from `export --user` unless `--include-telemetry` is passed) **unless** any version in its history has:
- `status in PROMOTED_WORK_ITEM_STATES`, or
- `visibility == "shared"`, or
- a truthy `regressed_from`.

By contrast, `bucket == "suggestion"` items **sync across the user's machines** in the user part (`loome-env/records.loome.jsonl` via `export --user`), because `is_local_only_telemetry` excludes only `telemetry`. Their lifecycle isolation rules are:
- default to `type: "improvement"`, `priority: "P3"`, `visibility: "private"`, `auto_start: false`, and initial `status` in `("intake", "needs_info", "deferred")`;
- skipped by auto-accept rules and `work-item next`, and isolated from default/`triage`/`prep`/`decide` views (inspect via `--view suggestions`);
- promoted to `bucket: "work"` on `decide --decision accept`;
- auto-archived after `suggestion_archive_ttl_days` (default `30` days; `null` disables) or via `work-item archive-stale --bucket suggestion` with `reason_code: "stale_suggestion"`.

### 5.3 Multi-Repo Visibility-Flip Convergence (`install/loome_install/sync.py`)

Both `loome sync` and `loome sync --records-only` execute a two-phase merge-then-export across `env_repo` (`--user`) and `central_repo` / project repos (`--project`):
1. **Phase A (merge)**: Pull and merge every available repo into the local SQLite store.
2. **Phase B (export)**: Export each repo from the merged store, then commit and push.

When a `work_item` transitions `private -> shared` (or `shared -> private`) on Machine A, Machine B observes the new revision before exporting either repo, avoiding ping-pong re-exports. If promoting the last private `work_item` empties `--user`, `sync.py` verifies every previously exported head ID now exists in the store as a `shared` `work_item` before permitting the empty `--user` export.

---

## 6. `loome_data.py` CLI & JSON Contract

All commands return the standard JSON envelope (`{"schema": 1, "ok": true, "data": ..., "warnings": []}` or `{"schema": 1, "ok": false, "error": {"code", "message", ...}}`); exit codes remain `0` ok, `1` error, `2` usage, `3` conflict.

- **`add <kind>`** (`kind` in `check|decision|feedback|note|release|research|testrun|work_item`):
  - `--type`: accepts `product|technical|process` (for `decision`) or `epic|feature|bug|improvement|chore|task` (for `work_item`).
  - `--visibility`: `private|shared` (for `work_item`).
  - `--parent`: parent `work_item` full ID (`wi-...`).
- **`update <ref>`**: same `--type`, `--visibility`, `--parent` flags; `--set key=null` clears optional fields (`parent`, `bucket`, `type` on decisions, private-only fields when keeping `private`).
- **`q`**:
  - `--kind`: any of the 8 kinds.
  - `--type`: accepts `DECISION_TYPES`, `WORK_ITEM_TYPES`, or `none`.
  - `--visibility`: `private|shared` (filters `work_item`).
  - `--parent`: any `work_item` ref (resolved via ID/alias/legacy/prefix) to match direct children, or `none` to match top-level `work_item`s.
  - `--brief`: includes `type` for both `decision` and `work_item`, and `visibility` for `work_item`, always leading with `number`/`full_number` (or `alias` when unnumbered).
- **`export`**:
  - `--user`: user part (`feedback`, `note`, private `work_item` excluding local-only telemetry, project-less records) + outgoing links from kept sources. Implies `--include-private`.
  - `--project SLUG`: shared records naming `SLUG` + outgoing links from kept sources with no private endpoints.
  - `--include-telemetry`: with `--user`, include raw unpromoted telemetry `work_item`s.

---

## 7. Alignment Reference for Tracks 2–5

| Area | Old name / shape | Scheme B contract |
| --- | --- | --- |
| Delivery CLI | `delivery.py intake ...` | `delivery.py work-item ...` (hard cut) |
| Stage gate | `delivery.py gate advance <iteration>` | `delivery.py gate advance <WI-ref>` |
| Stops | `stops track --issue REF` / `session_issues` | `stops track --work-item REF` / `session_work_items` |
| Worktree bind | `issue_ref` / `intake_ref` / `iteration_ref` | Single field `work_item_ref` (`--work-item`) |
| Workbench nav | `大盘 / 待决策 / 收件箱 / 蜂群 / 关系图` | `大盘 / 待决策 / 工作项 / 蜂群 / 关系图` |
| Status migration | `intake: new -> intake, accepted -> ready, linked -> in_progress`; `iteration/task: draft -> ready` | Unified 12-state `WORK_ITEM_STATES` |
| Importer (`iteration-record`) | `iteration`, `task`, `intake`, `led_to` | `work_item` (`epic`/`task`/`feature`), `parent`, companion `feedback` (`sources -> WI-`) |
