# Minimal plugin contract

Status: decided, 2026-12-03 (D-3444fb27, D-cc5f69bd, D-9e917fe7). No open questions. Nothing here is built. Workspace intake IN-b7d94a24.

Decisions this draft implements:

- D-db455d43: core defines only the skeleton; capabilities become plugins or similar structures as far as possible; the bot harness is loome plus bot plugins on `core/workflow`.
- D-3444fb27: first a minimal contract. It has three parts: a manifest with `id`, `version`, `requires_core`, `provides` and `config_schema`; a few pluggy extension points; and `plugins list` / `doctor`. The manifest is loome's own format, laid out after Agent Plugins. Claude Code `.claude-plugin/` files are generated output only. Gate auto-pass (D-122704e6) goes into the plugin config schema, layered and tighten-only, reusing `observe` / `suggest` / `enforce`. The first pilot is the bot's figma or docs capability. Moving delivery-workflow out of core comes last.

- D-cc5f69bd (revises D-3444fb27 on the hook library): pluggy-style semantics with a standard-library implementation. loome neither depends on nor vendors pluggy. Slots are `typing.Protocol` classes loaded from `pkg.mod:attr`. Command hooks as a second way to implement a point wait until the first non-Python plugin needs them. WASM, HTTP webhooks and long-running RPC plugins are out; a future long-running channel or runner reuses MCP's JSON-RPC.

- D-9e917fe7 (revises D-3444fb27 on the remaining details): one `plugin.json` with a `loome` namespace (Q1); no `depends` in v1 (Q2); only the project layer may loosen (Q4); gates keep `suggest` (Q5); bot plugins live inside loome (Q6).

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
| Ports | `core/channel/port.py`, `core/runner/port.py` (`Protocol`s) | channel and runner interfaces | kept; plugins provide them as slots (§3) |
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
        {"point": "prepare", "module": "plugin.py"},
        {"point": "after_run", "module": "plugin.py"},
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
| `requires_core` | A range over the **plugin API version**, an integer major that core states once. It is not the loome git commit. Adding an extension point or an optional argument keeps the major. Removing or changing one raises it. |
| `provides` | A list. Each entry is one of three kinds: `{"point", "module"}` for an extension-point implementation; `{"slot", "module", "object"}` for a port implementation (§3); `{"pointers"}` for an existing host-pointer file, which is reused unchanged. |
| `config_schema` | A path to a JSON Schema subset: `type`, `properties`, `enum`, `default`, `minimum`, `maximum` and `items`, plus the one loome keyword `x-loome-tighten` (§4). Core validates it with the standard library. |

Q1 (decided, D-9e917fe7). Manifest file: **one `plugin.json` with a `loome` namespace key**, as above. Codex and Cursor already read this layout, so the portable part needs no generation for them. A separate `loome-plugin.json` beside a generated `plugin.json` was rejected: it would mean two files per plugin.

Q2 (decided, D-9e917fe7). **No `depends` in v1.** `doctor` reports a missing slot provider instead. `depends` is added only when a pilot needs it.

## 3. Extension points and slots

Core owns three things: the step order (`STEPS`), the context object (`WorkflowContext`) and the recording in `RunStore`. Plugins attach in two ways.

**Slots** are exclusive providers of an existing port: `channel`, `runner`, `intake_source`, `transcripts` and `quota_reader`. Exactly one provider is active per slot. Config selects it, for example `"slots": {"channel": "dingtalk"}`. If two plugins provide the same slot and config selects neither, `doctor` reports an error.

**Extension points** are hooks. Each point has one calling style and one failure policy, both fixed by core. v1 starts with the points the request pipeline and the pilot need:

| Point | Step | Calling style | On a plugin error |
|---|---|---|---|
| `authorize` | authorize | approve or deny; every implementation runs and any deny wins | block (deny) |
| `route_options` | route | collect: each plugin adds the options it offers the planner, such as `doc: true` | skip that plugin, log it |
| `prepare` | prepare | collect: set up the workspace for the run, such as a snapshot | block the run |
| `runner_request` | prepare, after the slot runner's request is built | modify, chained: add allowed tools, settings files or a system-prompt fragment to the `RunnerRequest`; it may only add, never remove a guard core set | block the run |
| `after_run` | after run, before polish | collect: work on the result, such as a Figma diff or a doc handoff | skip, log, report to the owner |
| `polish` | polish | modify, chained in load order: each implementation gets the previous draft | skip that plugin, keep the draft |
| `record` | record | collect | skip, log |

`sanitize` stays in core and has no extension point. It is the last scrub before `send`, so no plugin can undo it. `send` is the channel slot. `run` is the runner slot.

**Hook layer (decided, D-cc5f69bd).** Core implements the registry itself, in the standard library, in roughly 100–200 lines:

- Each point is declared once in core with its argument names, its calling style and its failure policy.
- Implementations run in the order of `plugins.enabled`. pluggy runs the last registered implementation first; loome does not.
- At registration, an implementation's arguments must be a subset of the point's arguments, as in pluggy. A mismatch disables that plugin, and `doctor` names it.
- A failing implementation is handled by the point's policy. A "skip" point logs the plugin and point name and goes on to the next implementation. A "block" point stops the run.
- Names follow pluggy's conventions (`hookspec` / `hookimpl` style), so a later switch to pluggy stays cheap. A good moment to reconsider it is when wrapper-style or late-registered hooks are needed.

Command hooks are the planned second way to implement a point: JSON in and JSON out, the same shape as Claude Code hooks, with the decision carried in the JSON rather than in the exit code. v1 leaves them out. They are added when the first non-Python plugin needs them.

## 4. Config layers

Plugin config lives under `plugins` in each existing config file. Layers apply in this order, and a later layer overrides an earlier one:

1. the plugin's schema defaults;
2. the project's `.loome/config/project.json` → `plugins`;
3. the person's `environments/<env>.json` → `plugins`;
4. the machine-local layer: the install's `local/` config, and `<state-root>/config/autopilot.json` for gates.

```json
"plugins": {
  "enabled": ["dingtalk", "claude-cli", "bot-figma"],
  "disabled": [],
  "slots": {"channel": "dingtalk", "runner": "claude-cli"},
  "config": {"bot-figma": {"modes": ["dev"]}}
}
```

- **Loading is explicit.** Only ids in `enabled` load, in list order, which is also the chain order for `polish`. `disabled` in any later layer removes an id. There is no auto-discovery and no entry points. Core finds plugins only in its known roots: core's bundled plugins, `adapters/`, the env repo's `plugins/` and `local/external/`.
- **Merging:** objects merge key by key, scalars and lists are replaced, and `enabled` is the exception that is appended to. The merged result is validated against each plugin's schema. A validation error disables that plugin and `doctor` names the key.
- **Tighten-only keys:** a schema property marked `"x-loome-tighten": ["off", "observe", "suggest", "enforce"]` (or `true` for booleans that may only go from `false` to `true`) can only move up that order in later layers. A lower value is rejected and reported; it is never silently applied.

Q4 (decided, D-9e917fe7). Who may loosen? The feedback chain's rule applies to every tighten-only plugin key: **only the plugin default and the project layer may set the lower end.** The person and machine layers may only tighten.

## 5. Gates in the plugin schema

D-122704e6 says each harness gate (H1–H6 and the hard gates) is configurable for whether it can pass automatically. Today that is `gates.<name>.auto_pass` (default `false`) in `autopilot.json`, capped by the tier ceiling (default `T1`). The draft moves gates into the schema of the plugin that owns them, and keeps the ceiling in core:

| Gate mode | Meaning |
|---|---|
| `enforce` | default: stop and wait for a person (HITL item) |
| `suggest` | pass with the recommendation, and file a non-blocking item the person confirms in a batch |
| `observe` | pass automatically and log it only |
| `off` | the gate is not evaluated (allowed only for gates the plugin marks optional) |

Here the order is reversed compared with the feedback chain: for gates, **tightening means moving toward `enforce`**. Hard gates (irreversible external actions, deletion of persistent data, credentials) are fixed at `enforce` by core and cannot be declared in a plugin schema. The autopilot tier ceiling still caps everything. `auto_pass: true` maps to `observe` and is read for one release, then retired.

Q5 (decided, D-9e917fe7). **Gates keep `suggest`** for "pass with the recommendation, confirm later". It matches "the system recommends, people confirm in a batch" from D-122704e6. Having only `enforce` and `observe` was rejected.

## 6. Commands

- `loome.py plugins list`: for each plugin it shows the id, version, source root, whether it is enabled, its load position, the slots and points it provides, the config layers that set it, and the reason it did not load, if any. It writes nothing.
- `loome.py doctor` gains these checks:
  - the manifest is valid;
  - `requires_core` is satisfied;
  - no unknown point or slot names appear;
  - every active slot has exactly one provider;
  - each plugin's merged config validates against its schema;
  - no tighten-only key was loosened;
  - no hard gate appears in a plugin schema;
  - generated host files match their manifests.
- A test helper in `dev/tests/`: load one plugin with a stub context and a fake `HOME`, and call one point.

## 7. Generated output

These are generated from manifests and never edited by hand (HA-6). This comes after v1, not inside it:

- Claude Code `.claude-plugin/plugin.json` and its marketplace entry, from the portable fields plus the `pointers`, `skills/` and `mcp.json` the plugin provides. This is where IN-124d12e7 connects.
- the skill table in `core/router.md`, from the skills plugins provide (blocker 3 of D-db455d43).

## 8. Pilot

After the contract is decided, the pilot is **bot-figma**. Today `bot_handoff.py` calls `bot_figma` in four places: an access check (`allowed`), a pre-run snapshot (`begin`), runner additions (`guard_settings`, `CHROME_TOOLS`, `system_prompt`) and a post-run diff (`finish`). These map to the `authorize`, `prepare`, `runner_request` and `after_run` points, plus one config key (the modes it runs in). docs would also need `route_options` and a send path, so it is the second pilot.

The pilot passes when all of these hold:

- the bot's figma behaviour is unchanged: the figma cases in the bot's existing tests (access, routing, hardening, MCP, incidents, dev worktrees) pass, and one new test loads the plugin with a stub context;
- `bot_handoff.py` no longer imports `bot_figma`;
- disabling the plugin in config removes the behaviour, and `plugins list` and `doctor` show it.

Q6 (decided, D-9e917fe7). **Bot plugins live inside loome**, because the bot is loome plus bot plugins. Project-specific values (projects, members, machine paths) stay in the workspace's `policy/*.json` as config layers. 〔Agent's reading of where inside loome: in `adapters/<tool>/`, following the existing rule that tool-specific content lives in the matching adapter and the existing `adapters/dingtalk/channel` and `adapters/claude-code/runner`; for example the pilot goes in `adapters/figma/`. No new top-level directory is added.〕

## 9. Not in v1

`depends`, entry-point discovery, lazy loading, permission declarations for plugins, running plugins in separate processes, numeric priorities, a marketplace, and moving delivery-workflow or the core hooks out of core (last, per D-3444fb27).
