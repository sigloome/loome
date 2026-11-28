# config_layers (research prototype)

Throwaway prototype for the config-layers survey (workspace `local/research/harness-agnostic-core/C-config-layers.md`). Not wired into `install/`.

- `layers.py inventory`: every agent config item on a machine, with its current location, expected owner, conflict and action.
- `layers.py snapshot`: splits the real config into `project/`, `person/`, `environments/` layers. It keeps secret names only and fails if any secret value appears in the output.
- `layers.py restore`: regenerates host files (Claude `.mcp.json` with `${NAME}`, Codex `config.toml` with `env_vars`, settings, Codex trust, user skill pointers) into a target HOME and clone. It also checks externals and the secrets the environment needs.
- `layers.py measure`: compares what the agent can do in two environments: permission rules, hooks, MCP servers, preferences and user skills.

`install/loome_install/retention.py` (moved there for `loome restore`) implements per-side-effect retention modes (decisions.md "retention modes: declaration and enforcement"):
- `resolve` merges loome defaults, the project's modes and lower-only overrides. In a repo without a committed `.loome/config/`, everything becomes `strip`.
- `apply` writes clone-local `.git/info/exclude` and `info/attributes` sections, the required `filter.loome` config, and marked `.gitignore` lines (controlled repos only). It also merges a `# loome` doctor line into the repo's own hook manager file.
- `check` reports forbidden staged or committed paths, unfiltered fragments and missing pointers.
- `clean` is the git clean filter.

Tests: `dev/tests/test_config_layers.py`.

It only reads the real HOME. It writes only to the paths given on the command line.
