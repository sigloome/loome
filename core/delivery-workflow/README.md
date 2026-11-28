# delivery-workflow

The generic delivery workflow: intake → iterations → tasks → engineering phases → release. Three skills drive it:

- [`triaging-intake`](../skills/triaging-intake/SKILL.md): collect requests, triage them, and start accepted ones.
- [`requirements-management`](../skills/requirements-management/SKILL.md): iterations and tasks, breakdown, progress, and timesheets.
- [`development-workflow`](../skills/development-workflow/SKILL.md): the engineering phases, gates and evidence.

Tool specifics live in adapters (`adapters/<tool>/requirements/`, `intake/`, `timesheet/`, `docs-sync/`). Project specifics live in the project's config. See decisions.md, "2026-11-28 (delivery workflow port: decided by the agent)".

Python standard library only.

## Layout

| Path | What it is |
| --- | --- |
| `delivery.py` | the agent CLI (below) |
| `config.py`, `data.py`, `data_shim.py`, `intake.py`, `gates.py` | config lookup, the `loome data` client and its stand-in, the intake queue, the stage gates |
| `pure.py` and its modules | pure helpers: daily allocation, sync intent, work summary, git snapshot, spec checks |
| [docs/intake.md](docs/intake.md) | intake states, fields, priorities, rules |
| [docs/bug-workflow.md](docs/bug-workflow.md) | bugs: report, reproduce, root cause, regression test, notify |
| [docs/iteration-record.md](docs/iteration-record.md) | iterations and decisions as records |
| [docs/stages.md](docs/stages.md) | engineering phases, gate evidence, work-item status mapping |
| [docs/frontend-task-card.md](docs/frontend-task-card.md) | the front-end task card checked at `planned` |
| [docs/tech-design-doc.md](docs/tech-design-doc.md) | how to write a technical design document |
| [docs/interaction-protocol.md](docs/interaction-protocol.md) | how the skills hand over, identities, work time and timesheets |
| `config/` | `delivery.example.json`, `intake-rules.example.json` |

## Paths used in commands

`<loome>` is the install in use: `.loome` at the repo root when the repo has a repo-scope install (`.loome/install-ledger.json` exists), otherwise `~/.loome`.

- Delivery CLI: `python3 -B <loome>/core/delivery-workflow/delivery.py <command> …`
- Project records: `python3 -B <loome>/core/delivery-workflow/delivery.py data <command> …`, the `loome data` command line (`core/store/README.md`) passed through unchanged to whichever store is installed

## Project config

The project commits `.loome/config/delivery.json` at its repo root. `delivery.py` finds it by `--config`, then `LOOME_DELIVERY_CONFIG`, then `<git top level>/.loome/config/delivery.json`. Relative paths in it resolve against the repo root. No machine paths, accounts or secrets go in it.

| Key | Meaning |
| --- | --- |
| `schema_version` | `1` |
| `project` | project slug; every record gets it as `project` |
| `entrypoints.requirements` | `{"skill", "provider"}`; `provider` names an adapter with a `requirements/` port, or `local` for local records only |
| `entrypoints.development` | `{"skill", "method"}`; the development method the project uses |
| `entrypoints.spec_review` | `{"method"}` |
| `intake.rules` | the intake rules file (see [docs/intake.md](docs/intake.md)) |
| `intake.guide` | the project's human doc for intake: channels, how to read each, time fields |
| `workdir` | folder for per-iteration working files such as `gate-evidence.json`; must be git-ignored. Default `<state root>/work` |
| `project_docs` | other human docs the skills read, by role (for example `{"requirements_provider": "project/delivery/<provider>.md"}`) |
| `reporting_timezone`, `daily_budget`, `precision` | timesheet settings |
| `policies` | `worktree`, `spec_before_mr`, `human_acceptance_before_merge`, `automatic_estimates`, `background_settlement` |
| `repositories` | per logical repo: `rules`, `spec_style`, `locations`, `indexes`, `notes` |
| `profile_rule` | how to turn the repository catalog into a task profile |

### Worked example: the current workspace

The workspace keeps the same settings in `project/delivery/`. They map one to one:

| Workspace | loome |
| --- | --- |
| `project/delivery/project.json` (all keys) | the same keys in `.loome/config/delivery.json`; `project_id` becomes `project` |
| `project/delivery/intake-rules.json` | `intake.rules` points to it, unchanged (same schema) |
| `project/delivery/intake.md` | `intake.guide` |
| `project/delivery/<provider>.md` (the provider rules) | `project_docs.requirements_provider` |
| `local/intake/items/*.json` | `intake` records (`loome data import --from iteration-record`) |
| `local/requirements/<id>/` | `workdir: "local/requirements"`; the iteration's `workdir` field names its folder |
| `IN-YYYYMMDD-NNN` IDs | `legacy` on the imported record, so they still resolve |

## delivery.py

stdout is one JSON envelope, as for `loome data`: `{"schema": 1, "ok": true, "data": …, "warnings": […]}` or `{"schema": 1, "ok": false, "error": {"code", "message"}}`. Exit codes: 0 ok, 1 error, 2 usage, 3 conflict (a record changed underneath; read it again). `gate check` also prints `PASS …` or `BLOCK …` to stderr.

| Command | What it does |
| --- | --- |
| `config` | the resolved config, rules file, workdir and data CLI in use |
| `data <command> …` | runs `loome data <command> …` (the store, or the shim) with its own envelope and exit codes |
| `tasks <iteration>` | the iteration's tasks (records whose `parent` is it) |
| `intake add/list/show/decide/edit/repro/start/apply-rules …` | the intake queue; see [docs/intake.md](docs/intake.md) |
| `gate check --evidence FILE [--phase P]` | check a phase's gates against an evidence file; writes nothing |
| `gate advance <iteration> --phase P --evidence FILE --by WHO [--rework-reason R]` | check, then record the phase and work-item status on the iteration |
| `allocate`, `prepare-sync`, `summary`, `snapshot`, `check-specs` | pure helpers, JSON on stdin; see [docs/interaction-protocol.md](docs/interaction-protocol.md) |

## Records

| Record | Kind | Key fields |
| --- | --- | --- |
| intake item | `intake` (private) | `status`, `source`, `ref`, `requester`, `assignee`, `kind`, `repos`, `priority`, `received_at`, `due`, `history`, `work_items` |
| iteration (requirement) | `iteration` | `status` (7 states), `phase`, `work_type`, `workdir`, `sources`, `origin`, `external_refs` |
| task | `task` | `parent`, `status`, `external_refs`, `acceptance`, `repos` |
| decision | `decision` | `status`, `question`, `recommendation`, `decision`, `decided_by`, `user_words`; linked `applies_to` |

Links: intake `led_to` iteration; decision `applies_to` iteration or task; `supersedes`; `duplicate_of`.

## Data access before `loome data` lands

`data.py` runs, in order: the CLI named by `LOOME_DATA_CLI`; `core/store/loome_data.py` next to this folder; otherwise `data_shim.py`, a JSON-file stand-in with the same envelope for a subset of the commands: `init`, `add`, `update`, `get`, `q` (including `--path`), `history`, `link` and its removal. It has no `merge`, `export`, `import`, `conflicts` or `resolve`. The shim keeps its file at `--db`, `LOOME_DATA_DB`, or `<state root>/data/loome-shim.json`. It goes away once the store is on `main`.
