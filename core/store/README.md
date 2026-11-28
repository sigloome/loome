# store

The project data store. Agents read and write project data only through the `loome data` CLI (`loome_data.py`). The storage behind it is an adapter. The first version uses local SQLite on each machine (`adapters/sqlite/store/`). See decisions.md, "2026-11-28 (first-version data store: decided by the agent)".

Python standard library only.

## Records

| kind | ID prefix | alias | private |
| --- | --- | --- | --- |
| decision | `dec-` | `D-xxxxxxxx` | no |
| iteration | `it-` | `IT-xxxxxxxx` | no |
| task | `task-` | `T-xxxxxxxx` | no |
| release | `rel-` | `R-xxxxxxxx` | no |
| research | `res-` | `RS-xxxxxxxx` | no |
| intake | `in-` | `IN-xxxxxxxx` | yes |
| note | `note-` | `N-xxxxxxxx` | yes |

- **IDs and aliases:**
  - An ID is the kind prefix plus a UUIDv7.
  - The alias is the kind letter plus the last 8 hex characters of the ID.
  - A reference may be the full ID, the alias (any case), a `legacy` value such as `1.1.2/D-501`, or a unique ID prefix of at least 6 characters.
  - An ambiguous reference fails with `ambiguous` and lists the candidates.
- **Data:** a JSON object with a required `title`.
  - Iterations and tasks have `status` in the 7 work-item states (`draft` by default). Decisions are `proposed`, `decided` or `rejected`.
  - A task's `parent` is its one iteration.
  - `projects`, `scopes` (`<repo>:<path glob>`), `topics` and `legacy` are lists of strings.
- **Versions:** every change is a new version. A version is identified by a hash of its ID, kind, parent hashes and data, and its `rev` is the length of its longest chain. Old versions are never changed.
- **Links:** typed edges `src rel dst` (`supersedes`, `applies_to`, `ships_in`, `led_to`, `relates`, …).
  - They are stored as add and remove events, and a link is present unless a remove event names it.
  - `dst` may also be an external reference (a URL or `repo:…`).
  - A record that is the target of a present `supersedes` link drops out of queries unless `--include-superseded` is given.
- **Private kinds** (`intake`, `note`) stay on the machine. Export and merge leave them out, and their links too, unless `--include-private` is given.

## CLI

```bash
python3 <install>/core/store/loome_data.py [--db PATH] <command> …
```

The database is `<state root>/data/loome.db`, using the state root of the install in use. `--db` or `LOOME_DATA_DB` overrides it.

| command | what it does |
| --- | --- |
| `init` | create the store (an existing one is left as it is) |
| `add <kind> --title … [--status/--project/--parent] [--data JSON\|-\|@file] [--set k=v] [--op-id ID] [--dry-run]` | add a record. Repeating the same `--op-id` returns the first result |
| `update <ref> [--expect-rev N] [fields…] [--replace]` | write a new version. A stale `--expect-rev` fails with exit 3 |
| `get <ref> [--fields a,b]` | one record with its links |
| `q [--kind] [--project] [--status] [--linked REF [--rel R]] [--path repo:path] [--text T] [--include-superseded] [--fields]` | query records |
| `history <ref>` | every version of a record |
| `link` / `unlink <src> <rel> <dst>` | add or remove a link |
| `merge <file.db\|export.jsonl> [--include-private] [--dry-run]` | merge another store or export into this one |
| `conflicts` | list records changed on both sides, with both versions |
| `resolve <ref> --take ours\|theirs` or `--data JSON` | settle a conflict with a version whose parents are both heads |
| `export [--out FILE] [--include-private]` | JSONL export: versions, heads, conflicts and link events |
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

### As a git merge driver

When the database file is tracked in git:

```bash
git config merge.loome-data.driver "python3 <install>/core/store/loome_data.py merge-driver %O %A %B"
echo '*.db -diff -text merge=loome-data' >> .gitattributes
```

A clean merge completes normally. If both sides changed a record, git stops with the file conflicted. Run `conflicts`, then `resolve` each record, then `git add` the file and commit. Whether loome sets this up on install, or merging stays a manual command, is not decided yet.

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
