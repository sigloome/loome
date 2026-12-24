# delivery-workflow

The generic delivery workflow: unified `work_item` tree (with private `feedback` sidecar) → engineering phases → release. Three skills drive it:

- [`triaging-intake`](../skills/triaging-intake/SKILL.md): collect requests, triage them, and start accepted ones.
- [`requirements-management`](../skills/requirements-management/SKILL.md): iterations and tasks, breakdown, progress, and timesheets.
- [`development-workflow`](../skills/development-workflow/SKILL.md): the engineering phases, gates and evidence.

Tool specifics live in adapters (`adapters/<tool>/requirements/`, `intake/`, `timesheet/`, `docs-sync/`). Project specifics live in the project's config. See decisions.md, "2026-11-28 (delivery workflow port: decided by the agent)".

Python standard library only.

## Layout

| Path | What it is |
| --- | --- |
| `delivery.py` | the agent CLI (below) |
| `config.py`, `data.py`, `work_items.py`, `gates.py` | config lookup, the `loome data` client, the unified work-item queue (with private `feedback` sidecar), the stage gates |
| `inputs.py`, `callbacks.py` | Tier-1 private input ledger (`inputs`), declarative post-lifecycle callbacks and outbox (`callbacks`) |
| `decision_check.py` | the decision recheck behind `decisions`, for review |
| `pipeline.py` | automatic feedback chain config parsing, presets and resolution (`pipeline status`) |
| `branches.py` | local branches and worktrees: overview per requirement, cleanup plan, confirmed cleanup with saved refs, restore (`branches overview\|plan\|clean\|restore`); settings under `delivery.branches`, listed in the module |
| `branch_push.py` | ordinary push to a shared branch on the owner's list, with every refusal checked (`branches push`) |
| `personal_main.py` | personal main branch (`<prefix>/<user>/master`): status, rebuild from upstream main + unmerged branches, auto-push (`personal-main status\|sync`) |
| `testing.py` | tests as the definition of done: select, run, record and check an item's tests |
| `ports.py`, `leases.py` | dev server ports per service with a preflight, and leases on scarce shared resources |
| `pure.py` and its modules | pure helpers: daily allocation, sync intent, work summary, git snapshot, spec checks |
| [docs/intake.md](docs/intake.md) | intake states, fields, priorities, rules |
| [docs/bug-workflow.md](docs/bug-workflow.md) | bugs: report, reproduce, root cause, regression test, notify |
| [docs/iteration-record.md](docs/iteration-record.md) | iterations and decisions as records |
| [docs/stages.md](docs/stages.md) | engineering phases, gate evidence, work-item status mapping |
| [docs/ports.md](docs/ports.md) | dev server ports: declaring them, the preflight, singleton leases, migrating a project's own slot and lease tools |
| [docs/prototype-flow.md](docs/prototype-flow.md) | from a product manager's prototype to a released product |
| [docs/tests.md](docs/tests.md) | tests as the definition of done: the flow, naming tests after items, selection, full-suite policy, runs |
| [docs/test-rubric.md](docs/test-rubric.md) | the pass/fail rubric for that flow, for the agent and the reviewer |
| [docs/frontend-task-card.md](docs/frontend-task-card.md) | the front-end task card checked at `planned` |
| [docs/tech-design-doc.md](docs/tech-design-doc.md) | how to write a technical design document |
| [docs/interaction-protocol.md](docs/interaction-protocol.md) | how the skills hand over, identities, work time and timesheets |
| `config/` | `project.example.json`, `intake-rules.example.json`, `pipeline-presets/` (`minimal@1`, `standard@1`, `full@1`) |

## Paths used in commands

`<loome>` is the install in use: `.loome` at the repo root when the repo has a repo-scope install (`.loome/install-ledger.json` exists), otherwise `~/.loome`.

- Delivery CLI: `python3 -B <loome>/core/delivery-workflow/delivery.py <command> …`
- Tests: `python3 -B <loome>/core/delivery-workflow/delivery.py test select|run|record|status|policy|trigger …` ([docs/tests.md](docs/tests.md))
- Project records: `python3 -B <loome>/core/delivery-workflow/delivery.py data <command> …`, the `loome data` command line (`core/store/README.md`) passed through unchanged to whichever store is installed

## Project config

The settings live in the project's `.loome/config/project.json` (see `core/router.md`, "Project config"): workflow settings in its `delivery` object, project docs and locations in `paths`. `delivery.py` finds the file by `--config`, then `LOOME_PROJECT_CONFIG`, then the project config the one resolver finds (`loome_install/projectcfg.py`: `.loome/projects/<slug>/config/project.json` of the central place when the project has one, else `<git top level>/.loome/config/project.json`, else the mapped project's). Relative paths resolve against the checkout (the repo root), never the central worktree. No machine paths, accounts or secrets go in it. Example: [config/project.example.json](config/project.example.json).

| Key | Default | Meaning |
| --- | --- | --- |
| `paths.intake_rules` | none (no rules: nothing is auto-accepted) | the intake rules file (see [docs/intake.md](docs/intake.md)) |
| `paths.intake_guide` | none | the project's human doc for intake: channels, how to read each, time fields |
| `paths.requirements` | `<state-root>/requirements` | folder for per-iteration working files such as `gate-evidence.json`; must be git-ignored |
| `paths.requirements_provider_rules` | none | the project's rules for its requirements provider: breakdown, status meanings, closing, timesheets |
| `delivery.project` | none | project slug; every record gets it as `project` |
| `delivery.entrypoints.requirements` | | `{"skill", "provider"}`; `provider` names an adapter with a `requirements/` port, or `local` for local records only |
| `delivery.entrypoints.development` | | `{"skill", "method"}`; the development method the project uses |
| `delivery.entrypoints.spec_review` | | `{"method"}` |
| `delivery.reporting_timezone`, `daily_budget`, `precision` | | timesheet settings |
| `delivery.policies` | | `worktree`, `spec_before_mr`, `review_gate` (who accepts: a person or loome, per iteration; [docs/stages.md](docs/stages.md#review-gate-who-accepts)), `automatic_estimates`, `background_settlement` |
| `delivery.repositories` | | per logical repo: `rules`, `auto_accept` (bool or retry/resume policy object, default disabled; [docs/stages.md](docs/stages.md#per-repo-auto-accept-d-332f350e)), `spec_style`, `locations`, `indexes`, `notes` |
| `delivery.profile_rule` | | how to turn the repository catalog into a task profile |
| `delivery.ports` | none | per service: `ports` it may use, `singleton`, `lease`, `command`, `env`, `repo`, `note` ([docs/ports.md](docs/ports.md)) |
| `delivery.tests` | none | per logical repo: test file globs, commands, count pattern, map rules, full-suite policy ([docs/tests.md](docs/tests.md)); runner recipes in `adapters/test-runners/` |
| `delivery.pipeline` | `minimal@1` (all chain stages off) | automatic feedback chain preset, stage overrides, per-check modes, thresholds and `person_approval`; personal overrides and `sessions` consent live in the env repo's `environments/<env>.json` |

### Worked example: the current workspace

The workspace keeps the same settings in `project/delivery/`. They map one to one:

| Workspace | loome |
| --- | --- |
| `project/delivery/project.json` (all keys) | the same keys under `delivery` in `.loome/config/project.json`; `project_id` becomes `delivery.project` |
| `project/delivery/intake-rules.json` | `paths.intake_rules` points to it, unchanged (same schema) |
| `project/delivery/intake.md` | `paths.intake_guide` |
| `project/delivery/<provider>.md` (the provider rules) | `paths.requirements_provider_rules` |
| `local/intake/items/*.json` | `intake` records (`loome data import --from iteration-record`) |
| `local/requirements/<id>/` | `paths.requirements: "local/requirements"`; the iteration's `workdir` field names its folder |
| `IN-YYYYMMDD-NNN` IDs | `legacy` on the imported record, so they still resolve |

## delivery.py

stdout is one JSON envelope, as for `loome data`: `{"schema": 1, "ok": true, "data": …, "warnings": […]}` or `{"schema": 1, "ok": false, "error": {"code", "message"}}`. Exit codes: 0 ok, 1 error, 2 usage, 3 conflict (a record changed underneath; read it again). `gate check` also prints `PASS …` or `BLOCK …` to stderr.

| Command | What it does |
| --- | --- |
| `config` | the config file and repo root, `project`, the resolved `paths` (intake rules, intake guide, requirements workdir, provider rules), `entrypoints`, the data CLI and the known intake sources |
| `pipeline status` | the resolved automatic feedback chain preset, stages, per-check modes, thresholds, `person_approval`, `sessions` consent, and where each value came from |
| `personal-main status\|sync [--repo DIR] …` | inspect or rebuild `<prefix>/<user>/master` (default `loome/<user>/master`) in an isolated temp worktree and auto-push with `--force-with-lease` (`--dry-run`, `--no-push`, `--no-fetch`, `--archive`, `--branch`) |
| `self-apply <branch>` | loome's own repository only (the source checkout this install was made from): rebase, `dev/check.sh --changed`, independent review, fast-forward and push `main`, reinstall; `safety_paths` names the safety-relevant files it changed; a refusal names its `error.code` and leaves `main` as it was, unless `error.sha` is set (merged, then the push or reinstall failed) |
| `data <command> …` | runs `loome data <command> …` with its own envelope and exit codes |
| `tasks <work_item>` | the work item's children (records whose `parent` is it) |
| `decisions <work_item> [--path repo:path …]` | review: the decisions binding the work item and the changed paths, with superseded, revised, undecided and conflicting ones flagged ([stages.md](docs/stages.md), DV-11) |
| `work-item add/list/next/show/decide/edit/repro/start/complete/attach-report/archive/archive-stale/callback-add/link/unlink/apply-rules …` | the unified work-item queue (12 states, `work` vs `telemetry` vs `suggestion` buckets, curated `--view`s; raw provenance stored on private `feedback` `FB-` sidecars); see [docs/intake.md](docs/intake.md) |
| `inputs add/q/promote/prune …` | Tier-1 machine-local private input ledger (`<state-root>/inputs/<yyyy-mm>.jsonl`, 90d TTL, mode 0600) |
| `callbacks list/emit …` | declarative post-lifecycle callbacks (`notify` -> handoff draft, internal `loop` / `unblock` hooks) |
| `hitl route --type …` | channel-agnostic HITL routing (who to contact, where, fallback chain, quiet hours & cooldowns) |
| `handoff draft/list/show/edit/reject/defer/send …` | human-gated outbound handoff drafts (G1 trust-zone scan, G2 allowlist, G3 `--confirm` + `--sha256`, G4 idempotent receipt) |
| `gate check --evidence FILE [--phase P] [--work-item REF]` | check a phase's gates against an evidence file (and pre-release `blocks_release`/`warns_release` links for `merged`/`released`/`completed`); writes nothing |
| `gate advance <WI-ref> --phase P --evidence FILE --by WHO [--rework-reason R]` | check, then record the phase and work-item status on the work item (blocks `released`/`completed` on open `blocks_release` work items; warns on `warns_release` and at `merged`) |
| `gate pre-release <WI-ref>` | list hard (`blocks_release`) and soft (`warns_release`) pre-release work items and open counts for a work item; writes nothing |
| `test select\|run\|record\|status\|policy\|trigger …` | select/run/record/check work-item tests, check full-suite policy, or print scheduled full-suite trigger setup (`agent-cron` default; `launchd`/`cron`/`manual` optional, print-only; [docs/tests.md](docs/tests.md)) |
| `ports list`, `ports preflight <service>`, `ports run <service>` | dev server ports: validate and show them, pick a free one before starting, or pick and start ([docs/ports.md](docs/ports.md)) |
| `lease acquire/renew/release/release-all/preempt/check/status/migrate …` | advisory leases on scarce shared resources, such as a singleton dev server; busy exits 3 ([docs/ports.md](docs/ports.md)) |
| `allocate`, `prepare-sync`, `summary`, `snapshot`, `check-specs` | pure helpers, JSON on stdin; see [docs/interaction-protocol.md](docs/interaction-protocol.md) |

## Records

| Record | Kind | Key fields |
| --- | --- | --- |
| work item | `work_item` (`WI-`, `private` or `shared`) | `type` (`epic\|feature\|bug\|improvement\|chore\|task`), `status` (12 unified states: `intake`, `needs_info`, `deferred`, `ready`, `in_progress`, `verifying`, `released`, `done`, `declined`, `duplicate`, `cancelled`, `archived`), `visibility`, `bucket` (`work\|telemetry\|suggestion`), `parent`, `phase`, `priority`, `repos`, `acceptance`, `external_refs` |
| feedback sidecar | `feedback` (`FB-`, always private) | `title`, `channel_origin`, `reports`, `prep`, `callbacks`, `rule_match`, `repro_attempt`, `requester`, `raw_text`, `source` |
| decision | `decision` (`D-`, shared) | `status`, `type`, `scope`, `repos`, `question`, `recommendation`, `decision`, `decided_by`, `user_words`; linked `applies_to` |

Links: feedback `sources` work_item; work_item `parent` tree (replaces `led_to`); work_item `derived_from` work_item/decision; work_item `depends_on` work_item; work_item `relates`; work_item `blocks_release` work_item (hard release gate); work_item `warns_release` work_item (soft release reminder); decision `applies_to` work_item; `supersedes`; `revises`; decision `conflicts_with` decision; `duplicate_of`.

## Data access

`data.py` runs `core/store/loome_data.py` from the same loome tree, or the CLI named by `LOOME_DATA_CLI`. The database is the store's default (`<state-root>/data/loome.db`), or `--db` / `LOOME_DATA_DB`.

## Scheduled model tasks

These examples are for explicit local chores that need an agent. Replace the absolute paths, give the scheduler a PATH that includes the configured runners, and keep the prompt in a private persistent file. Use one label per job. First add `--dry-run` to the command to check the quota pool without starting a run. Both examples run at 09:00. Install at most one for a given job.

```cron
0 9 * * * cd /path/to/project && /path/to/python3 -B /path/to/delivery.py run start --scheduled --task-type chore --cwd /path/to/project --prompt-file /path/to/prompt.txt
```

```xml
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>Label</key><string>com.loome.scheduled.chore</string>
  <key>WorkingDirectory</key><string>/path/to/project</string>
  <key>ProgramArguments</key><array>
    <string>/path/to/python3</string><string>-B</string><string>/path/to/delivery.py</string>
    <string>run</string><string>start</string><string>--scheduled</string>
    <string>--task-type</string><string>chore</string>
    <string>--cwd</string><string>/path/to/project</string>
    <string>--prompt-file</string><string>/path/to/prompt.txt</string>
  </array>
  <key>StartCalendarInterval</key><dict>
    <key>Hour</key><integer>9</integer><key>Minute</key><integer>0</integer>
  </dict>
</dict></plist>
```

The project must be a Git working directory on a branch. The launcher and the runner use that same project so repository-local state resolution works. A queued or interrupted run checks the original directory and branch again. Preserve the prompt while a job is queued or waiting. Timer chores share `slots.scheduled` (default one). Each `run start` creates a separate occurrence, even when a previous occurrence is still waiting. For an existing quota wait, use the tick or `run resume-due` so the original run keeps its identity. Keep the autopilot tick enabled to drain queued jobs and quota waits. A host's built-in recurring task remains under that host's control.

Read `last_result` in `delivery.py run list` for the bounded, redacted agent report. A `ready` row means the runner finished. Check the report for the task's actual outcome. Scheduled runs reject `--out`. These examples do not replace the existing local full-suite or feedback reconciliation commands. Both deterministic tasks still run directly under the OS scheduler, with no transcript or test output sent to a model.
