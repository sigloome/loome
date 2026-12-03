# Harness architecture: core skeleton and plugins

Updated: 2026-12-02. Checks that a change to the harness keeps the pipeline a skeleton and adds capabilities as plugins. Enabled when the change touches harness code or declaration files (Python, shell, `*.json` declarations) in the loome repository (`core/`, `adapters/`, `install/`, `profiles/`, `practices/`) or in a bot harness built on loome (wherever a workspace keeps it). Pure prose, rule or rubric edits do not enable it.

Sources: loome decision "2026-12-02 (harness core is a skeleton; capabilities are plugins; the bot is loome plus bot plugins)" and the "Core skeleton and plugins" rule in loome's `AGENTS.md`; the microkernel architecture pattern (a minimal core plus plug-in modules); [pluggy hook specifications](https://pluggy.readthedocs.io/en/stable/) (extension points as declared contracts); [VS Code contribution points](https://code.visualstudio.com/api/references/contribution-points) (declaration separate from code).

Evidence: the diff, the pipeline code it touches, the existing extension points (`adapters/*/`, `pointers.json`, `user/extensions.json`, `core/environments/`) and the recorded plugin-contract decisions (`delivery.py data q --kind decision --project loome --text …`).

**Pipeline code** here means the skeleton: loome's request pipeline (`core/workflow/`), the port definitions (`core/channel/`, `core/runner/`, `core/connectors/`), the plugin and adapter loaders in `install/`, and the bot's pipeline entry and stage code. Capabilities that still live under `core/` (for example `delivery-workflow/`, the skills and the `router.md` table) are not pipeline code; until they are moved out, changes to them are checked by the other dimensions.

The checks bind new and changed code. Hard-wiring that already exists and that the change does not extend is an out-of-scope finding, recorded for the migration work.

| ID | Check: passes when | Corresponding standard | Default level |
|---|---|---|---|
| HA-1 | A new capability (channel, runner, host or tool adapter, hook, mode, bot feature) enters through an existing extension point, not through a direct import or a new call written into pipeline code | Local addition (microkernel: capabilities outside the core) | Must-fix |
| HA-2 | Pipeline code added or changed names no specific capability, host, channel, runner or tool; such names appear only in the matching plugin, adapter or config | Local addition (loome `AGENTS.md`: the concept layer names no specific tool) | Must-fix |
| HA-3 | Bot code runs on loome's `core/workflow` pipeline stages; the change adds no stage, loop or pipeline step that duplicates one loome already has | Local addition (decision: the bot is loome plus bot plugins) | Must-fix |
| HA-4 | Where a capability has several variants (modes, hosts, channels, runners), the change keeps their differences in the variant's plugin, adapter or existing config surface, not in new `if`/`match` branches on their names in shared pipeline code; a single variant needs no new config | Fowler smell: Switch Statements | Must-fix |
| HA-5 | The change adds no new hand-maintained list of capabilities to pipeline code; entries added to an existing hand-maintained registry (such as the `router.md` table) pass until a generator exists | Local addition (decision blocker 3) | Suggestion |
| HA-6 | Files that loome already generates for a host (from `pointers.json` and adapter modules) are changed in their loome source, not by hand in the generated output | Local addition (decision blocker 5) | Must-fix |
| HA-7 | Until a plugin-contract decision exists among the `project=loome` decision records (`delivery.py data q --kind decision --project loome --text …`), the change uses the existing extension points and introduces no new registration mechanism; once it exists, the change follows it | Local addition | Must-fix |

Do not report: hard-wiring in code the change does not touch (record as an out-of-scope finding); general code duplication (CS-1) or speculative configuration (CX); the skeleton's own concerns (stage order, extension-point contracts, plugin loading, the record store); hand-written tool-specific files in an adapter directory; a capability the recorded decisions explicitly keep in core.
