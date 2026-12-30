# Minimal plugin contract

Status: decided, 2026-12-03 (D-db455d43, D-3444fb27, D-cc5f69bd, D-9e917fe7, D-a76ab94e); revised 2026-12-30 (D-b316daef, D-3c54d6d4: plugin `requires` dependencies and `sysmon` / `scheduling` ports). No open questions. Built so far: manifest (including `requires`), config layers, dependency resolver and registry in `core/workflow/` (IN-980fbf76, WI-02f44072); `loome.py plugins list` and `doctor` static plugin checks in `install/loome_install/`; `sysmon` (`adapters/macos/sysmon`) and `scheduling` (`adapters/scheduling`) port adapters; and the DingTalk meeting adapter in the admitted chat workflow (IN-408af911). General pipeline wiring and the planned figma or docs pilot remain pending. Workspace intake IN-b7d94a24.

Decisions this draft implements:

- D-db455d43: core defines only the skeleton; capabilities become plugins or similar structures as far as possible; the bot harness is loome plus bot plugins on `core/workflow`.
- D-3444fb27: first a minimal contract. It has three parts: a manifest with `id`, `version`, `requires_core`, `provides` and `config_schema`; a few pluggy extension points; and `plugins list` / `doctor`. The manifest is loome's own format, laid out after Agent Plugins. Claude Code `.claude-plugin/` files are generated output only. Gate auto-pass (D-122704e6) goes into the plugin config schema, layered and tighten-only, reusing `observe` / `suggest` / `enforce`. The first pilot is the bot's figma or docs capability. Moving delivery-workflow out of core comes last.

- D-cc5f69bd (revises D-3444fb27 on the hook library): pluggy-style semantics with a standard-library implementation. loome neither depends on nor vendors pluggy. Slots (called providers below) are `typing.Protocol` classes loaded from `pkg.mod:attr`. Command hooks as a second way to implement a point wait until the first non-Python plugin needs them. WASM, HTTP webhooks and long-running RPC plugins are out; a future long-running channel or runner reuses MCP's JSON-RPC.

- D-9e917fe7 (revises D-3444fb27 on the remaining details): one `plugin.json` with a `loome` namespace (Q1); no `depends` in v1 (Q2, later revised by D-b316daef); only the project layer may loosen (Q4); gates keep `suggest` (Q5); bot plugins live inside loome (Q6).
- D-a76ab94e (revises Q4 of D-9e917fe7 for gates): the machine layer's `autopilot.json` may also loosen gates, capped by the tier ceiling.
- D-b316daef, D-3c54d6d4 (revise Q2 of D-9e917fe7, keeping `PLUGIN_API = 1`): declarative `extensions.loome.requires` (`ports` and `plugins`, canonical objects only, with `optional` and stdlib SemVer comparator ranges), two-phase static validation + priority-queue Kahn's topological sort (preserving `plugins.enabled` tie-breaking) + strict DAG cycle detection + runtime load cascade, transitive disable protection for gate-bearing plugins, bounded depth-2 sub-plugin discovery, and `sysmon` / `scheduling` exclusive ports (`core/workflow/ports.py`).

Each "Q" below records the question the user answered, and the answer. Everything else follows from the decisions above or from current code.

## 1. What exists today

The contract absorbs these mechanisms rather than adding a sixth one beside them.

| Mechanism | Where | What it declares | Kept, wrapped or replaced |
|---|---|---|---|
| Adapter package | `adapters/<pkg>/pointers.json` plus an optional stdlib `module` | host pointers (hooks, skills, MCP), rendering and health checks | wrapped: the manifest points at the existing `pointers.json` |
| Core hooks | `core/hooks/pointers.json` | host hook events and commands | kept; they become a core plugin later, together with delivery-workflow |
| User extensions | `<env>/extensions.json` (skill, hook, rule, connector, external) | the person's own add-ons | wrapped: one extension is one small plugin and the same manifest fields apply |
| Environments | `core/environments/*.json` | which skills and settings a host or bot loads | kept as config layers (§4) |
| Request pipeline | `core/workflow/request.py`, `STEPS` plus one `handlers` dict | one handler per step | replaced by extension points (§3); the step order and `RunStore` recording stay in core |
| Ports | `core/channel/port.py`, `core/runner/port.py` (`Protocol`s) | channel and runner interfaces | kept; plugins provide them as providers (§3) |
| Feedback-chain modes | `delivery.pipeline` with `off` / `observe` / `suggest` / `enforce` | per-stage strictness | reused for gates (§5) |

## 2. Manifest

A plugin is a directory with `plugin.json` at its root. The layout follows Agent Plugins 1.0.0: the portable fields sit at the top level, and `skills/` and `mcp.json` stay where other tools look for them. Everything specific to loome sits under one namespace key, which other tools ignore.

```json
{
  "name": "bot-figma",
  "version": "0.1.0",
  "description": "Figma draft snapshots and diffs for bot dev runs",
  "extensions": {
    "loome": {
      "id": "bot-figma",
      "requires_core": ">=1,<2",
      "provides": [
        {"point": "prepare", "impl": "loome_figma.plugin:prepare"},
        {"point": "runner_request", "impl": "loome_figma.plugin:runner_request"},
        {"point": "after_run", "impl": "loome_figma.plugin:after_run"},
        {"point": "polish", "impl": "loome_figma.plugin:polish"},
        {"point": "record", "impl": "loome_figma.plugin:record"},
        {"pointers": "pointers.json"}
      ],
      "config_schema": "config.schema.json"
    }
  }
}
```

| Field | Meaning |
|---|---|
| `id` | Unique, `[a-z0-9][a-z0-9._-]*`, the same rule as user extensions. It is the config key and the name in `plugins list`. |
| `version` | Semver of the plugin. The top-level `version` is used, so the two never differ. |
| `requires_core` | A range over the **plugin API version**: an integer major that core states once, as `PLUGIN_API = 1` in its registry module. It is not the loome git commit. The syntax is comma-separated comparisons on that integer (`>=1,<2`). Adding an extension point or an optional argument keeps the major; removing or changing one raises it. |
| `provides` | A list. Each entry is one of three kinds: `{"point", "impl"}` for an extension-point implementation; `{"provider", "impl"}` for a port implementation (§3); `{"pointers"}` for an existing host-pointer file, which is reused unchanged. `impl` is a `pkg.mod:attr` path, resolved with `pkgutil.resolve_name` from the plugin's directory. 〔Agent's reading of D-cc5f69bd's "loaded from config by `pkg.mod:attr`": the manifest carries the path, and the config's `enabled` list decides whether it loads.〕 |
| `requires` | Optional object with `ports` and/or `plugins` lists (canonical objects only, no string shorthands; D-b316daef). `ports[]` entries are `{"port": "<port_name>", "optional"?: bool}` where `port` is in `PORTS` and not provided by the same plugin. `plugins[]` entries are `{"id": "<plugin_id>", "version"?: "<semver range>", "optional"?: bool}` where `version` uses comma-separated SemVer 2.0.0 comparators (`>=`, `<=`, `==`, `!=`, `>`, `<`). Duplicate targets, self-dependencies and unknown keys are manifest errors. |
| `config_schema` | A path to a JSON Schema subset: `type`, `properties`, `required`, `additionalProperties` (default `false`, so a mistyped key is an error), `enum`, `default`, `minimum`, `maximum` and `items`, plus two loome keywords: `x-loome-tighten` (§4) and `x-loome-optional` (§5). Core validates it with the standard library. |

Q1 (decided, D-9e917fe7). Manifest file: **one `plugin.json` with a `loome` namespace key**, as above. Codex and Cursor already read this layout, so the portable part needs no generation for them. A separate `loome-plugin.json` beside a generated `plugin.json` was rejected: it would mean two files per plugin.

Q2 (decided, D-9e917fe7; revised by D-b316daef, D-3c54d6d4). **Hybrid port + plugin-ID `requires` (additive under `PLUGIN_API = 1`).** Explicit loading stays intact: loome never silently enables or installs missing dependencies. Static `resolve()` validates required `ports` and `plugins` (with SemVer ranges and installed-but-disabled candidate hints), rejects all active dependency cycles (including cycles through `optional: true` edges) with exact cycle paths (`a -> b -> a`), and computes `load_order` via priority-queue Kahn's topological sort keyed by `plugins.enabled` position (so independent plugins keep their exact `enabled` order, while dependents load after both required and satisfied optional dependencies). During `load()`, a runtime import/registration failure cascades to required dependents without importing them, while optional dependents still load and record `degraded_reasons`. Discovery scans depth-1 directories and bounded depth-2 sub-plugin directories (when a depth-1 directory has no `plugin.json`, e.g. `adapters/macos/sysmon/plugin.json`).

## 3. Extension points and providers

Core owns three things: the step order (`STEPS`), the context object (`WorkflowContext`) and the recording in `RunStore`. Plugins attach in two ways.

**Providers** implement an existing port. There are two kinds:

- **Exclusive:** `channel`, `runner`, `orchestration`, `sysmon` and `scheduling`. Exactly one provider is active for a run. Config selects it, for example `"providers": {"channel": "dingtalk"}`. If two enabled plugins provide the same exclusive port and config selects neither, `doctor` reports an error. `SysmonProvider` and `SchedulingProvider` protocols live in `core/workflow/ports.py` (implemented by `adapters/macos/sysmon/` and `adapters/scheduling/`).
- **Collect:** `intake_source`, `transcripts`, `quota_reader` and `scheduled_task`. Every enabled provider is used, because several adapters provide them at once today (claude-code, codex and antigravity each read their own quota and transcripts; tapd and dingtalk are both intake sources; maintenance plugins register periodic scan/deferred tasks on `scheduled_task`, defined in `core/workflow/scheduled_task.py`).

The name `providers` avoids a clash with the run-concurrency `slots` in `autopilot.json` and `core/workflow/slots.py`.

**Extension points** are hooks. Each point has one calling style and one failure policy, both fixed by core. v1 starts with the points the request pipeline and the pilot need:

| Point | Step | Calling style | On a plugin error |
|---|---|---|---|
| `authorize` | authorize | approve or deny; every implementation runs and any deny wins | block (deny) |
| `route_options` | route | collect: each plugin adds the options it offers the planner, such as `doc: true` | skip that plugin, log it |
| `prepare` | prepare | collect: set up the workspace for the run, such as a snapshot; a plugin that finds it does not apply to this run (for example, no access) turns itself off for the run instead of denying it | block the run |
| `runner_request` | prepare, after the runner provider's request is built | modify, chained: add allowed tools, settings files or a system-prompt fragment to the `RunnerRequest`; it may only add, never remove a guard core set | block the run |
| `after_run` | the end of the `run` step, inside its `RunStore` row (no new step) | collect: work on the result, such as a Figma diff or a doc handoff | skip, log, report to the owner |
| `polish` | polish | modify, chained in load order: each implementation gets the previous draft | skip that plugin, keep the draft |
| `record` | record | collect: problems and notes for the run's record | skip, log |

`sanitize` has no extension point. It is the last scrub before sending, so no plugin can undo it. `run` is the runner provider. 〔Agent's reading, part of the migration: today the polish (humanizer) and sanitize steps run inside the DingTalk channel adapter (`adapters/dingtalk/channel/outbound.py`), and the `Channel` protocol in `core/channel/port.py` has no send method. The migration moves sanitize into core, moves the humanizer into a `polish` plugin, and adds `send` to the `Channel` protocol, so that sending is the channel provider's job.〕

**Q3, hook layer (decided, D-cc5f69bd).** Core implements the registry itself, in the standard library, in roughly 100–200 lines:

- Each point is declared once in core with its argument names, its calling style and its failure policy.
- Implementations run in topological `load_order` (breaking ties by `plugins.enabled` order). pluggy runs the last registered implementation first; loome does not.
- At registration, an implementation's arguments must be a subset of the point's arguments, as in pluggy. A mismatch disables that plugin, and `doctor` names it.
- A failing implementation is handled by the point's policy. A "skip" point logs the plugin and point name and goes on to the next implementation. A "block" point stops the run.
- Names follow pluggy's conventions (`hookspec` / `hookimpl` style), so a later switch to pluggy stays cheap. A good moment to reconsider it is when wrapper-style or late-registered hooks are needed.

Command hooks are the planned second way to implement a point: JSON in and JSON out, the same shape as Claude Code hooks, with the decision carried in the JSON rather than in the exit code. v1 leaves them out. They are added when the first non-Python plugin needs them.

## 4. Config layers

Plugin config lives under `plugins` in each existing config file. Layers apply in this order, and a later layer overrides an earlier one:

1. the plugin's schema defaults;
2. the project layer: the project's `.loome/config/project.json` → `plugins`, plus, for a bot deployment, the workspace's bot `policy/*.json` files (Q6), read as part of this layer;
3. the person's `environments/<env>.json` → `plugins`;
4. the machine-local layer: the install's `local/` config, and `<state-root>/config/autopilot.json` for gates.

```json
"plugins": {
  "enabled": ["dingtalk", "claude-cli", "bot-figma"],
  "disabled": [],
  "providers": {"channel": "dingtalk", "runner": "claude-cli"},
  "config": {"bot-figma": {"gates": {"protected-page-edit": "enforce"}}}
}
```

- **Loading is explicit.** Only ids in `enabled` load, in topological `load_order` with `plugins.enabled` order as tie-breaker, which is also the chain order for `polish`. There is no auto-discovery and no entry points. Core finds plugins only in its known roots: core's bundled plugins, `adapters/`, the env repo's `plugins/` and `local/external/`.
- **Merging:**
  - Objects merge key by key, and scalars are replaced.
  - `enabled` and `disabled` are appended to across layers. An id in the merged `disabled` list never loads, even if it is also in `enabled`. Any layer may add to either list, with one exception: a plugin whose schema declares gates (§5) — as well as any transitive required plugin dependency or sole/selected viable enabled provider of a required port of an enabled gate-bearing plugin (D-b316daef, D-3c54d6d4) — may be disabled only by the project layer, because disabling it would drop those gates, which is a loosening.
  - `providers` is replaced key by key, so a later layer can choose a different provider for one port.
  - The merged result is validated against each plugin's schema. A validation error disables that plugin, and `doctor` names the key.
- **Tighten-only keys:** a schema property marked `"x-loome-tighten": ["off", "observe", "suggest", "enforce"]` (or `true` for booleans that may only go from `false` to `true`) can only move up that order in later layers. A lower value is rejected and reported; it is never silently applied.

Q4 (decided, D-9e917fe7). Who may loosen? The feedback chain's rule applies to every tighten-only plugin key: **only the plugin default and the project layer may set the lower end.** The person and machine layers may only tighten, except that the machine layer may loosen gates (§5, D-a76ab94e).

## 5. Gates in the plugin schema

D-122704e6 says each harness gate (H1–H6 and the hard gates) is configurable for whether it can pass automatically. Today that is `gates.<name>.auto_pass` (default `false`) in `autopilot.json`, capped by the tier ceiling (default `T1`). The contract moves each gate into the schema of the plugin that owns it, reusing the feedback chain's modes, and keeps the ceiling in core. As in the feedback chain, **tightening means moving toward `enforce`**:

| Gate mode | Meaning |
|---|---|
| `enforce` | default: stop and wait for a person (HITL item) |
| `suggest` | pass with the recommendation, and file a non-blocking item the person confirms in a batch (Q5) |
| `observe` | pass automatically and log it only (what `auto_pass: true` means today) |
| `off` | 〔Agent's reading: the gate is not evaluated; allowed only where the plugin's schema marks the gate `x-loome-optional: true`.〕 |

The autopilot tier ceiling still caps every gate, whatever its mode.

〔Agent's reading, for the migration: `auto_pass: true` is read as `observe` until every gate has moved into a plugin schema, then the key is retired.〕

**Who may loosen a gate (decided, D-a76ab94e, revises Q4 for gates).** Gates are the one exception to Q4. The machine layer (`<state-root>/config/autopilot.json`) may loosen a gate to `suggest` or `observe`, and so may the project layer; the tier ceiling (default `T1`) still caps both. The person's env layer may only tighten. Every other tighten-only key follows Q4.

Q5 (decided, D-9e917fe7). **Gates keep `suggest`** for "pass with the recommendation, confirm later". It matches "the system recommends, people confirm in a batch" from D-122704e6. Having only `enforce` and `observe` was rejected.

## 6. Commands

- `loome.py plugins list` (`[--json]`): for each discovered plugin it shows the id, version, source root, whether it is enabled, its `enabled` and topological load positions, the providers and points it provides, its declared `requires` and resolved status, the config layers that set it, any `degraded_reasons` for optional dependencies, and the reason it cannot load, if any. It writes nothing and imports no plugin code.
- `loome.py doctor` gains these checks:
  - the manifest is valid (including `requires` canonical objects and SemVer comparator syntax);
  - `requires_core` is satisfied;
  - no unknown point or port names appear;
  - every exclusive port in use has exactly one selected provider;
  - all required `requires.ports` and `requires.plugins` (including SemVer ranges) are satisfied with no dependency cycles, and unsatisfied optional dependencies are surfaced as warnings;
  - each plugin's merged config validates against its schema;
  - no tighten-only key was loosened outside the layers allowed to (Q4, and D-a76ab94e for gates), and no plugin that declares gates (or any transitive required dependency / sole required-port provider of one) was disabled outside the project layer;
  - generated host files match their manifests.
- A test helper in `dev/tests/`: load one plugin with a stub context and a fake `HOME`, and call one point.

## 7. Generated output

These are generated from manifests and never edited by hand (HA-6). This comes after v1, not inside it:

- Claude Code `.claude-plugin/plugin.json` and its marketplace entry, from the portable fields plus the `pointers`, `skills/` and `mcp.json` the plugin provides. This is where IN-124d12e7 connects.
- the skill table in `core/router.md`, from the skills plugins provide (blocker 3 of D-db455d43).

## 8. Pilot

After the contract is decided, the pilot is **bot-figma**. 〔Agent's reading: D-3444fb27 allows figma or docs; figma goes first because docs also needs `route_options` and a send path.〕 Today `bot_handoff.py` uses `bot_figma` in six ways, and each maps to one point:

| Today | Point |
|---|---|
| access check `allowed` plus pre-run snapshot `begin` (both on one line, `bot_handoff.py:1151`); a failed access check only turns figma off for the run | `prepare` |
| runner additions `guard_settings`, `CHROME_TOOLS` and `system_prompt` (`:509`, `:512`, `:543`) | `runner_request` |
| post-run diff `finish` (`:1209`, `:1230`) | `after_run` |
| `figma.problems` fed into the run's failure record (`:1210`, `:1231`) | `record` |
| `denied_line` appended to the reply when figma is off (`:1234`) | `polish` |
| figma baselines that keep a non-dev run going (`:1180`) | `prepare`, through the context it sets |

The pilot passes when all of these hold:

- the bot's figma behaviour is unchanged: the figma cases in the bot's existing tests (access, routing, hardening, MCP, incidents, dev worktrees) pass, and one new test loads the plugin with a stub context;
- `bot_handoff.py` no longer imports `bot_figma`;
- disabling the plugin in config removes the behaviour, and `plugins list` and `doctor` show it.

Q6 (decided, D-9e917fe7). **Bot plugins live inside loome**, because the bot is loome plus bot plugins. Project-specific values (projects, members, machine paths) stay in the workspace's `policy/*.json` as config layers. 〔Agent's reading of where inside loome: in `adapters/<tool>/`, following the existing rule that tool-specific content lives in the matching adapter and the existing `adapters/dingtalk/channel` and `adapters/claude-code/runner`; for example the pilot goes in `adapters/figma/`. No new top-level directory is added.〕

## 9. Not in v1

Entry-point discovery, auto-enabling or auto-installing dependencies, multi-version side-by-side plugin loading, lazy loading, permission declarations for plugins, running plugins in separate processes, numeric priorities, a marketplace, and moving delivery-workflow or the core hooks out of core (last, per D-3444fb27).
