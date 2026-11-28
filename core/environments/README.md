# environments

Environment profiles: where a harness runs (docs/decisions.md 2026-11-28, config layers). `loome restore --env <name>` reads `<name>.json`; the person layer's `environments/<name>.json` replaces whole keys.

| Key | Meaning |
| --- | --- |
| `connectors.project` / `connectors.person` | Whether the project's and the person's connectors are on here |
| `enabled` | `null` (all) or the list of connector names that are on |
| `extensions.person` | Whether the person's own extensions (skills, hooks, rules, externals) are rendered here; off in `bot` |
| `permissions` | Permission rules added at user level here, in the policy format of `install/loome_install/permissions.py`. `local` allows interpreters, package managers, `curl` and `scp`; the others add nothing beyond `core/permissions.json` |

Only an environment profile may loosen the security posture. Of the posture settings, restore applies the `permissions` rules; the permission mode, sandbox and network settings are not applied yet.

Not here: tool-specific settings (they go in `adapters/`), a deployment's own authorisation (such as a bot's member and mode policy, which stays in the deployment).
