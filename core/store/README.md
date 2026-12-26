# store

The project data store. Agents read and write project data only through the `loome data` CLI (`loome_data.py`). The storage behind it is an adapter. The first version uses local SQLite on each machine (`adapters/sqlite/store/`). See decisions.md, "2026-11-28 (first-version data store: decided by the agent)".

Python standard library only.

## Records

| kind | ID prefix | alias | private |
| --- | --- | --- | --- |
| decision | `dec-` | `D-xxxxxxxx` | no |
| work_item | `wi-` | `WI-xxxxxxxx` | per-record (`data["visibility"]`: `"private"` or `"shared"`) |
| feedback | `fb-` | `FB-xxxxxxxx` | yes |
| release | `rel-` | `R-xxxxxxxx` | no |
| research | `res-` | `RS-xxxxxxxx` | no |
| testrun | `tr-` | `TR-xxxxxxxx` | no |
| check | `ck-` | `CK-xxxxxxxx` | no |
| note | `note-` | `N-xxxxxxxx` | yes |

- **IDs and aliases:**
  - An ID is the kind prefix plus a UUIDv7. Imported records instead get a UUIDv5 derived from the project and the import key, so the same import on two machines produces the same records.
  - The alias is the kind letter plus the last 8 hex characters of the ID.
  - **The user's number comes first.** A record that has the user's own number (the first `legacy` value) is printed with `number` (`D-258`, `IN-20261128-001`, an iteration's `9.9.9`) and, when the stored value is qualified, `full_number` (`9.9.9/D-501`). They lead every record in `loome data` and `delivery` output, before `alias`. People and documents are given the `number`; the alias names only a record without one (such as one created in loome). A bare `number` taken from a qualified one is not a ref: pass `full_number`.
  - A reference may be the full ID, the alias (any case), a `legacy` value such as `9.9.9/D-501`, or a unique ID prefix of at least 6 characters.
  - An ambiguous reference fails with `ambiguous` and lists the candidates.
- **Data:** a JSON object with a required `title`.
  - Work items (`work_item`) carry `type` (`epic`, `feature`, `bug`, `improvement`, `chore`, `task`; default `feature`), `status` in the 12 unified states (`intake`, `needs_info`, `deferred`, `ready`, `in_progress`, `verifying`, `released`, `done`, `declined`, `duplicate`, `cancelled`, `archived`; default `intake`), optional `bucket` (`work`, `telemetry`, or `suggestion`), optional `parent` (another `work_item` ID; cycles and self-parents are refused), and `visibility` (`private` or `shared`). When `visibility` is omitted, items in `intake`/`needs_info`/`deferred`/`declined`/`duplicate`, items with `bucket` in `("telemetry", "suggestion")`, or items carrying private-only fields default to `private`; other items default to `shared`. Unlike raw unpromoted `telemetry` items (which stay machine-local), `suggestion` items sync across the user's machines in the user part (`export --user`). Private-only channel/raw provenance fields (`channel_origin`, `reports`, `prep`, `callbacks`, `rule_match`, `repro_attempt`) are refused on `shared` work items and belong on a linked private `feedback` (`FB-`) record (`sources` → `WI-`). See [docs/design/work-item-unified-contract.md](../../docs/design/work-item-unified-contract.md).
  - Decisions are `proposed`, `decided` or `rejected`. Checks are `draft`, `active`, `suspect` or `retired` (`draft` by default) and carry `kind` (`test`, `guard` or `rubric`), `statement`, `level` (`must-fix` or `suggestion`), `derived_from` (non-empty list of upstream references), `source_rev`, `scopes`, `impl`, `oracle_evidence` and `counts`.
  - Decisions carry optional labels: `type` (`product`, `technical` or `process`), `scope` (`loome`, `project` or `person`; one value, not the `scopes` list) and `repos` (affected business repos by registry name). Both `type` and `scope` are optional so older records stay valid; other values are refused and `--set type=null` clears one (`core/delivery-workflow/docs/iteration-record.md`, "Product and technical decisions"). Captured decisions also record `source` (`{host, session_id, turn_id, ts, ledger_id}`).
  - `projects`, `scopes` (`<repo>:<path glob>`, or `<repo>@<branch>:<path glob>`), `repos` (`<repo>` or `<repo>:<branch>`), `topics` and `legacy` are lists of strings.
  - Any record may carry a lifecycle `stage` (`prototype`, `dev` or `online`; optional for older records, `q --stage none` lists them). When `repos` or `scopes` include branches, `stage` is derived from or validated against them (`proto/<name>` → `prototype`, `main`/`master`/`prod`/`production`/`release/*`/`v<semver>` → `online`, other branches → `dev`); `release` records always derive `online`. Mixing branches from different stages in one record is refused. Once a decision has a `stage`, `update` refuses to change it in place; promote it by creating a new record in the later stage and linking it with `promotes`, `supersedes` or `revises`.
- **Versions:** every change is a new version. A version is identified by a hash of its ID, kind, parent hashes and data, and its `rev` is the length of its longest chain. Old versions are never changed.
- **Test runs** (`testrun`) record one run of a repo's tests: command, selection, counts, outcome, commit. They link `verifies` to the work items they prove, and are written by `delivery.py test` (`core/delivery-workflow/docs/tests.md`).
- **Links:** typed edges `src rel dst` (`supersedes`, `revises`, `promotes`, `applies_to`, `ships_in`, `sources`, `blocks_release`, `warns_release`, `relates`, `verifies`, …).
  - They are stored as add and remove events, and a link is present unless a remove event names it.
  - `dst` may also be an external reference (a URL or `repo:…`).
  - A record that is the target of a present `supersedes` link drops out of queries unless `--include-superseded` is given; with it, the record carries `superseded_by`.
  - A record that is the target of a `revises` link stays in queries and carries `revised_by`: the revising records' numbers (in the full form also their aliases and `legacy` values) (just the `id` when the reviser isn't in this store). Its old text holds only where the revisers leave it standing.
  - A `promotes` link connects a record in a later stage to one in an earlier stage (`prototype` → `dev` → `online`); both endpoints must be store records with stages and `stage(src) > stage(dst)`. The promoted target stays queryable under its own stage and carries `promoted_by`.
- **Private records** (`feedback`, `note`, and `work_item` with `visibility != "shared"`) never go into a project repo. Export and merge leave them out, and any link event whose source or target is private too, unless `--include-private` (or `export --user`) is given; `loome sync` keeps them, with records that name no project, in the user's private env repo (the user part).

## CLI

```bash
python3 <install>/core/store/loome_data.py [--db PATH] [--no-sync] <command> …
```

The database is `<state root>/data/loome.db`, using the state root of the install in use. `--db` or `LOOME_DATA_DB` overrides it. `--db` may also name a JSONL export, for example one git left conflicted. It is loaded in memory, and written back after a write command.

Read commands (`get`, `q`, `history`, `projects`) automatically pull remote records when `sync.auto` is enabled and the `sync.pull_ttl_seconds` TTL has elapsed (via `adapters/git/records_pull.py`), degrading with a warning if offline. Pass `--no-sync` (top-level or on `get`/`q`/`history`/`projects`) or set `LOOME_RECORDS_SYNC=0` to skip the pull; `LOOME_RECORDS_PULL_TTL` overrides the TTL in seconds.

| command | what it does |
| --- | --- |
| `init` | create the store (an existing one is left as it is) |
| `add <kind> --title … [--status/--project/--parent/--type/--visibility/--scope/--repo/--stage] [--id ID \| --key KEY] [--data JSON\|-\|@file] [--set k=v] [--op-id ID] [--dry-run]` | add a record. `--key` derives a deterministic UUIDv5 ID so machines converge; repeating the same `--op-id` returns the first result |
| `update <ref> [--expect-rev N] [fields…] [--replace]` | write a new version. A stale `--expect-rev` fails with exit 3 |
| `get <ref> [<ref> …] [--brief] [--clip N] [--fields a,b]` | one record with its links; several refs give a list, and a ref that matches nothing becomes an error entry plus a warning. `--brief` keeps `number` and `full_number` (`alias` only for a record without a number), `rev`, `status`, `type`, `visibility`, `scope`, `stage`, `repos`, `date`, `title`, `text` (the decision, else the next text field), `revised_by`, `superseded_by`, `promoted_by` and `conflicts`; `--clip N` implies it and cuts `title` and `text` (default 100, `0` keeps them whole) |
| `q [--kind] [--project] [--status] [--type T] [--visibility V] [--parent REF] [--scope S] [--stage S] [--branch NAME] [--linked REF [--rel R]] [--path repo:path] [--repo NAME] [--text T] [--include-superseded] [--limit N] [--offset N] [--brief] [--clip N] [--fields]` | query records; `--branch` keeps records with a version written on that git branch (each version records the writer's `branch` and `repo` beside its device and time, outside its hash; older versions have none) and adds `branch_versions`; `--brief` and `--clip` work as for `get`, and a limited result warns how many matched. `--type` filters decisions or work items (`none` for unlabelled); `--visibility` (`private`, `shared`) and `--parent` (ref or `none` for top-level) filter work items; `--scope` filters decisions; `--stage` keeps records in that stage (`prototype`, `dev`, `online`, or `none` for unstaged ones). `--repo` matches records that list the repo in `repos` (with or without `:branch`) or have a scope in it. `--text` searches `title`, `body`, `summary`, a check's `statement` and a decision's `question`, `recommendation`, `decision` and `user_words` |
| `history <ref>` | every version of a record |
| `link` / `unlink <src> <rel> <dst>` | add or remove a link |
| `merge <file.db\|export.jsonl> [--include-private] [--dry-run]` | merge another store or export into this one |
| `projects` | list the project slugs the project part names (the slugs `export --project` can write) |
| `conflicts` | list records changed on both sides, with both versions |
| `resolve <ref> --take ours\|theirs` or `--data JSON` | settle a conflict with a version whose parents are both heads |
| `export [--out FILE] [--include-private] [--user \| --project SLUG] [--include-telemetry] [--stable]` | JSONL export: versions, heads, conflicts and link events, then an `end` line with counts so a truncated file is rejected. `--user` keeps the user part (private kinds `feedback`/`note`, private `work_item`s excluding raw unpromoted `telemetry` unless `--include-telemetry` is passed, and records naming no project; implies `--include-private`), `--project` one project's shared part (shared records naming it in `project` or `projects`; link events go with their source record and never include private endpoints). `--stable` leaves the device and time out of the meta line, so the same records give the same bytes; a rewritten `--out` file that would not change is left alone. `loome sync` keeps these parts in the env repo and the project repos |
| `import --from <importer> --root DIR --project SLUG [--dry-run]` | read another format through an importer adapter (`adapters/<name>/store/importer.py`) and upsert it; see Import |
| `setup-merge [--repo DIR] [--pattern P …] [--remove]` | register the git merge driver for this clone only |
| `merge-driver %O %A %B` | git merge driver; merges `%B` into `%A` in place |

**Output:** stdout is one JSON envelope, `{"schema": 1, "ok": true, "data": …, "warnings": […]}` or `{"schema": 1, "ok": false, "error": {"code", "message", …}}`. A JSONL export written to stdout is the only exception.

**Exit codes:**
- 0: ok.
- 1: error (`not_found`, `ambiguous`, `invalid`, `storage`, …).
- 2: usage error.
- 3: conflict, meaning a stale revision, or open merge conflicts on the record being updated.
- `merge-driver`: 0 when the merge is clean, 1 while conflicts remain. This follows git's rules.

## Merge

`merge` brings in every version and link event that the other side has and this side lacks. Then, for each record:
- If the record is new here, it is added.
- If the other head is already in our history, nothing changes.
- If our head is in the other side's history, the record fast-forwards to their head.
- Otherwise both sides changed it. Our head is kept, the record is listed as a conflict, and `update` refuses to change it until `resolve` writes a version with both heads as parents.

Other details:
- Identical edits made on two machines hash the same, so they don't conflict.
- Links never conflict, because their events are simply combined.
- Conflicts carry over in later merges.
- A version whose hash doesn't match its content is rejected, and the whole merge is rolled back.

**Every merge writes a report**, whether it runs by hand or from git. The report is a JSON file with the summary counts and, for each conflict, both versions.
- When the database (or, for the driver, the repo) is inside a git work tree, it goes to `<git dir>/loome/merge-reports/`, so nothing untracked lands in the repo.
- Otherwise it goes to a `merge-reports/` directory next to the database.
- `merge` returns the report's path in `data.report`. The driver prints a one-line summary and the conflicting IDs to stderr.

### As a git merge driver

`setup-merge` registers the driver in the clone only:
- `merge.loome-data.*` goes into `.git/config`;
- a marked block goes into `.git/info/attributes`, by default for `*.loome.db` and `*.loome.jsonl`.

Tracked files are never edited. Running it again rewrites the same block, and `--remove` takes both out. The git side lives in `adapters/git/store_merge.py`.

The driver takes either a database or a JSONL export, and tells which by its content, since git passes temporary files. A tracked `.db` merges safely because both sides are opened with SQLite. A JSONL export is merged in memory and written back as an export. For data kept in git, prefer the JSONL export, because it diffs as text.

A clean merge completes normally. If both sides changed a record, git stops with the file conflicted. Run `loome data --db <that file> conflicts`, then `resolve` each record (this works the same for a `.db` and a `.jsonl`), then `git add` the file and commit. The driver prints only a summary, to stderr.

## Import

`import` calls an importer adapter's `read(root, project)`. That function returns items and issues, and writes nothing. Core then upserts each item by its import key:
- New keys are added. `create_only` fields (such as a status the source doesn't hold) are set only then.
- Keys whose imported fields changed get a new version. Imported fields that disappeared from the source are cleared.
- Fields edited in loome that the importer doesn't own are kept.
- Links the import created are tracked on each record and removed when the source stops naming them. Import link events have deterministic IDs (prefix `lnki-`), so the same import on two machines writes the same events and a removal made on one machine covers both after a merge. An import only removes its own link events; a link added by hand stays.
- Known edge: if one machine removes and re-adds an imported link while another has only seen the first removal, the other machine's later re-add can share an ID with the already-removed one. After a merge the link stays removed until that machine's next import adds it again.
- Running the same import twice changes nothing.

Anything the importer can't map cleanly is returned in `data.issues` with its source line, and the command adds a warning.

`iteration-record` reads the workspace layout used by the delivery workflow:

| Source | Becomes |
| --- | --- |
| `project/iterations/<code>-*/index.md` | a shared `work_item` (`type=epic`) |
| TAPD child stories listed in that index | shared `work_item`s (`type=task`) under the epic |
| `T-xx` design rows in that index | shared `work_item`s (`type=task`) under the epic |
| `decisions/decided-*.md` rows | decisions, linked `applies_to` the epic and any `T-xx` they mention, and tagged with `repos` from repo names found in `project/repositories.md`. Their status text gives the other links: "被 D-x 取代/推翻" and "取代/推翻 D-x" become `supersedes`; "取代 D-x 中/的…", "部分取代" and "修订 D-x" become `revises` |
| `local/intake/items/*.json` | private `work_item` records (with private-only provenance split into linked private `feedback` records when present) |
| `local/requirements/<id>/` | metadata on the matching `work_item`; otherwise a shared `work_item` (`type=feature`) whose status isn't known |

Issues it reports:
- rows with the wrong column count;
- statuses that mention 推翻 or 作废 without naming the decision they replace;
- links to `T-xx` tasks that don't exist;
- iterations whose status isn't in the source (set to `in_progress` on first import);
- "同上" rows (the title is kept, or copied from the previous row);
- requirement folders whose status is unknown.

## Port

A backend module (`adapters/<tool>/store/backend.py`) provides:
- `init(path, device_id)`;
- `open_store(path, readonly=False)`;
- `open_memory()`.

Each of these returns a handle with:
- `tx(dry_run=False)`, which is a context manager;
- `device_id()`;
- `get_version(hash)`, `versions(id)` and `put_version(v)`;
- `get_record(id)`, `records(kind=None)`, `find_alias(alias)`, `find_prefix(prefix)` and `set_head(id, kind, alias, head)`;
- `add_conflict(id, theirs, at)`, `conflicts(id=None)` and `clear_conflicts(id)`;
- `put_link_event(e)` and `link_events()`;
- `get_op(op_id)` and `put_op(op_id, digest, result)`.

`put_*` inserts only when the item is missing, and returns whether it did. All the logic lives in `ops.py`, so another backend (an HTTPS service, Postgres) only has to store and fetch these items. `LOOME_STORE_ADAPTER` chooses the adapter.
