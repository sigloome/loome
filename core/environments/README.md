# environments

Environment profiles: where a harness runs (docs/decisions.md 2026-11-28, config layers). `loome restore --env <name>` reads `<name>.json`; the person layer's `environments/<name>.json` replaces whole keys, except `permissions` (its rules are added) and `posture` / `delivery` (key by key).

| Key | Meaning |
| --- | --- |
| `connectors.project` / `connectors.person` | Whether the project's and the person's connectors are on here |
| `enabled` | `null` (all) or the list of connector names that are on |
| `extensions.person` | Whether the person's own extensions (skills, hooks, rules, externals) are rendered here: `true`, `false`, or `"owner"` (`bot`): rendered for no run, and the person's skills are listed in `local/owner-run.json` for the deployment to load only in runs the owner triggers |
| `permissions` | Permission rules added at user level here, in the policy format of `install/loome_install/permissions.py`. `local` allows loome's own record writes and edits inside the project (`files`: everything but loome's, the hosts' and secret files, which ask); the owner's own rules (interpreters, package managers, `curl`, `scp` …) come from their env repo's `environments/local.json`. The others add nothing beyond `core/permissions.json` |
| `hosts` | Person layer only, `local` only: the user's own host settings and hooks as `migrate user` recorded them (`{"claude-code": {"hooks": [...], "settings": {...}}}`), rendered back by the user install, and `permission_mode` and `sandbox`, this host's own values for the shared `posture` ones; refused in another environment's file |
| `posture` | `permission_mode` (`ask`, `accept-edits`, `bypass`), `sandbox` (true/false), `network` (true/false); each optional, absent keeps the host's default. `local` sets `"sandbox": false` by default (D-02a97955; the others set none); the user's own overrides (including `"sandbox": true` opt-in or `bypass`) live in their env repo's `environments/local.json` |
| `channels` | Whether external messaging channels may receive (`inbound`) and send (`outbound`) in this environment; specific channel bindings live in the deployment or channel adapter |
| `skills` | Bot-style run defaults (`all_modes`, `pinned_at_deploy`, `by_mode` allowlist per caller mode) so every mode gets the Skill tool narrowed by mode |
| `outbound` | Outbound channel defaults (for example `humanizer.skill` = `humanizer-zh` and `min_chars` threshold before sanitizing and sending) |
| `sessions` | Session record retention defaults (`persist_local: true` keeps session records on this machine only) |
| `delivery` | Person-layer delivery overrides, currently `delivery.pipeline`: `sessions` (true/false, default false; refused in `bot` and `cloud`) and `stages` (tighten-only: `signals`/`grouping` up to `observe`, `regression`/`report` up to `suggest`, never `enforce` and never lower than the project) |

Only an environment profile may loosen the security posture, and only `local` (`install/loome_install/posture.py`): `accept-edits`, `bypass`, `sandbox: false` or `network: true` for another environment is refused. Restore applies the `permissions` rules and the `posture` (see install/README.md, restore).

Not here: tool-specific settings (they go in `adapters/`), a deployment's own authorisation (such as a bot's member and mode policy, which stays in the deployment).
