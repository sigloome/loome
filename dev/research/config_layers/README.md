# config_layers (research prototype)

Throwaway prototype for the config-layers survey (workspace `local/research/harness-agnostic-core/C-config-layers.md`). Not wired into `install/`.

- `layers.py inventory`: every agent config item on a machine, with its current location, expected owner, conflict and action.
- `layers.py snapshot`: splits the real config into `project/`, `person/`, `environments/` layers. It keeps secret names only and fails if any secret value appears in the output.
- `layers.py restore`: regenerates host files (Claude `.mcp.json` with `${NAME}`, Codex `config.toml` with `env_vars`, settings, Codex trust, user skill pointers) into a target HOME and clone. It also checks externals and the secrets the environment needs.
- `layers.py measure`: compares what the agent can do in two environments: permission rules, hooks, MCP servers, preferences and user skills.

It only reads the real HOME. It writes only to the paths given on the command line.
