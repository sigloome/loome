# environments

Environment profiles: where a harness runs (docs/decisions.md 2026-11-28, config layers). `loome restore --env <name>` reads `<name>.json`; the person layer's `environments/<name>.json` replaces whole keys.

| Key | Meaning |
| --- | --- |
| `connectors.project` / `connectors.person` | Whether the project's and the person's connectors are on here |
| `enabled` | `null` (all) or the list of connector names that are on |
| `extensions.person` | Whether the person's own extensions (skills, hooks, rules, externals) are rendered here; off in `bot` |

Only an environment profile may loosen the security posture. Posture settings (permission mode, sandbox, network) are not applied by restore yet.

Not here: tool-specific settings (they go in `adapters/`), a deployment's own authorisation (such as a bot's member and mode policy, which stays in the deployment).
