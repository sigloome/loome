# Codex permission-audit guide

Host-specific details for `core/skills/auditing-permission-prompts/`.

## Data sources

| Source | Content |
| --- | --- |
| `$CODEX_HOME/sessions/**/rollout-*.jsonl` and `archived_sessions/` (default `~/.codex`) | Session rollouts: `*_approval_request` events, explicit `sandbox_permissions: "require_escalated"` calls, sandbox errors in tool outputs, `request_user_input` calls, and `"continue"` nudges |
| `$CODEX_HOME/config.toml` and `$CODEX_HOME/<env>.config.toml` | `approval_policy`, `sandbox_mode`, `[sandbox_workspace_write]` (`writable_roots`, `network_access`) |
| `$CODEX_HOME/rules/*.rules` and `<repo>/.codex/rules/*.rules` | Starlark `prefix_rule(pattern=[...], decision="allow"\|"prompt"\|"forbidden")` |

Rollouts do not record approval wait times or user button clicks, and may not persist every approval dialog. Any reason the user pastes from the UI takes precedence.

## Critical sandbox semantics

- **A Codex `allow` rule runs the command outside the sandbox.** Inside `sandbox_mode = "workspace-write"`, Codex already runs repo-local commands without prompting. Never add broad `allow` rules just to silence a sandbox write error.
- **Writable roots beat broad allow rules.** When a command fails inside the sandbox because it writes to a known local path outside the repo (such as loome's `<state-root>/data`), add that path to `sandbox_workspace_write.writable_roots` in `$CODEX_HOME/config.toml` (loome's `local` profile does this automatically on restore).
- **MCP tool approvals** are stored per server in Codex, not in `.rules` files.
- **Generated file:** never hand-edit `rules/loome.rules` (overwritten by `loome install`).

## Rule syntax and where changes belong

| Change kind | Syntax / target |
| --- | --- |
| Portable personal rule (Class A) | User's loome env repo (`environments/local.json`, rendered via `loome restore`), or a user-owned `.rules` file in `$CODEX_HOME/rules/` (e.g. `prefix_rule(pattern=["git", "status"], decision="allow")`) |
| Sandbox writable root (Class A/B) | `[sandbox_workspace_write] writable_roots = [...]` in `$CODEX_HOME/config.toml` |
| Team-shared ask/deny rule | Project `.loome/config/permissions.json` (rendered to `.codex/rules/loome.rules`; project command allows are intentionally not rendered as Codex allows) |
| Command-writing fix (Class B) | `AGENTS.md` / `<loome>/core/rules/shell-commands.md` / relevant skill |

Verify any new Starlark rule with `codex execpolicy check` before relying on it. Strictest matching rule wins (`forbidden > prompt > allow`).
