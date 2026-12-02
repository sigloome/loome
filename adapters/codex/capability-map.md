# Claude Code and Codex capability comparison

Checked on 2026-11-27. Codex version codex-cli 0.163.0, source compared against `github.com/openai/codex` commit `57b493a`. The Claude Code column was checked against the official docs at code.claude.com and reuses loome's earlier tests on Claude Code 2.1.332.

Labels:
- **Tested**: verified this time by running the Codex CLI under a fake `HOME`/`CODEX_HOME`. The Codex account on this machine cannot run a model, so the checks used `codex debug prompt-input`, `codex mcp list/get`, `codex execpolicy check`, and `codex exec` starting the MCP servers and hooks before the model request fails.
- **Verified in docs/source**: read in the official docs or source, with the origin given.
- **Earlier test**: a tested finding already in loome's `docs/decisions.md`.

The Codex docs address `developers.openai.com/codex/*` now redirects with a 308 to `learn.chatgpt.com/docs/*`. The addresses cited below are the redirected ones.

## Overview

| Capability | Claude Code | Codex | What loome does |
| --- | --- | --- | --- |
| skill location | `~/.claude/skills`, `.claude/skills`, plugin `skills/`; the frontmatter name and description can both be omitted (verified: code.claude.com/docs/en/skills, "Choose where skills load") | `.agents/skills` (each level from cwd to the repo root), `~/.agents/skills`, `/etc/codex/skills`, built-in (verified: learn.chatgpt.com/docs/build-skills; tested: prompt-input lists the loome skills in `~/.agents/skills`) | One set of symlinks per host; Codex uses the shared `.agents/skills` |
| skill symlink | Followed (earlier test) | Followed; the link name must equal the frontmatter `name` (earlier test) | Install checks that name matches the directory name |
| rules file | `CLAUDE.md` (user, project, `.claude/`, local), supports `@` imports; since v2.1.277 it reads `AGENTS.md` when there is no CLAUDE.md in the working directory or above (verified: code.claude.com/docs/en/memory, "AGENTS.md") | `AGENTS.md` (global in `$CODEX_HOME` plus one per level from the repo root to cwd, `AGENTS.override.md` takes priority, default limit 32 KiB); `project_doc_fallback_filenames` can add other file names (verified: learn.chatgpt.com/docs/agent-configuration/agents-md) | Not touched this time (`AGENTS.md` injection is off by default) |
| hook config location | `hooks` in `settings.json` (user, project, local, managed), plugin `hooks/hooks.json`, frontmatter of skills and subagents (verified: code.claude.com/docs/en/hooks, "Where hooks are configured") | `$CODEX_HOME/hooks.json`, `.codex/hooks.json` of a trusted project, `[hooks]` in each config.toml layer, plugins, `requirements.toml` (verified: learn.chatgpt.com/docs/hooks; tested: both the user-level and repo-level hooks.json load) | Write `.claude/settings.json` and `hooks.json` |
| hook format | `{"hooks": {Event: [{matcher, hooks: [{type: command, command, timeout}]}]}}` | Same format (verified: `codex-rs/config/src/hook_config.rs`) | Shared `core/formats/hooks-json` |
| hook events | 34, including the 6 common events, plus PermissionRequest, PostToolUseFailure, SubagentStart/Stop, Pre/PostCompact, Notification, etc. (verified: code.claude.com/docs/en/hooks, "Hook events") | SessionStart, SessionEnd, SubagentStart, SubagentStop, PreToolUse, PermissionRequest, PostToolUse, PreModelRequest, PostModelRequest, PreCompact, PostCompact, UserPromptSubmit, Stop, Interrupt (verified: learn.chatgpt.com/docs/hooks; the event names in the binary match) | The 6 Spec Kit common events have same-named events on both hosts, all mapped |
| hook payload | `session_id`, `transcript_path`, `cwd`, `hook_event_name`, `permission_mode`, etc. plus event fields (verified: same page, "Common input fields") | Same-named fields, plus `model` and `turn_id` (tested: stdin of SessionStart and UserPromptSubmit) | No conversion |
| hook output | Exit code 2 blocks; `hookSpecificOutput.additionalContext`, `permissionDecision` allow/deny/ask/defer (verified: same page, "JSON output") | Exit code 2 blocks; `additionalContext` (tested: the SessionStart context reaches the session), `permissionDecision` allow/deny, `ask` not supported (verified) | Avoid `ask` when writing hooks |
| hook matcher | Tool-name regex, such as `Bash`, `Edit\|Write` | Tool-name regex; shell is reported as `Bash`, and `apply_patch` also matches `Edit` and `Write` (verified: `codex-rs/core/src/hook_runtime.rs`, `hooks/src/engine/dispatcher.rs`) | Pass the matcher through as is |
| hook working directory | Commands can use `${CLAUDE_PROJECT_DIR}` (verified: same page) | Session cwd, no project directory variable (tested) | Repo-level commands use `$(git rev-parse --show-toplevel)` |
| hook trust | Not needed: hooks in settings run even before the folder is trusted (verified: code.claude.com/docs/en/permissions, "What runs before you trust a folder") | Runs only after the user trusts it; recorded in the user config.toml `[hooks.state."<file>:<event>:<group>:<index>"].trusted_hash`; `--dangerously-bypass-hook-trust` is valid for one run only (verified: `hooks/src/lib.rs`, `config_rules.rs`; tested: untrusted does not run, runs with the flag) | At install, write trust records for loome's own hooks using Codex's algorithm (tested: runs without the flag too) |
| MCP config location | The local and user scopes are both in `~/.claude.json`, the project scope in `.mcp.json` (verified: code.claude.com/docs/en/mcp, "MCP scopes") | `[mcp_servers.<name>]` in `config.toml` (user, trusted project), plugin `.mcp.json` (verified: learn.chatgpt.com/docs/extend/mcp) | Render Codex only; Claude is deferred |
| MCP variable expansion | Expands `${VAR}` and `${VAR:-default}` in command, args, env, url and headers (verified: same page, "Environment variable expansion") | Does not expand `${VAR}` or `$VAR` in `args`, `env`, `cwd` or `url` (tested; no expansion seen in the source) | Inject through the launcher `loome.py secret-exec` |
| MCP process environment | The docs do not say whether the whole environment is inherited, only that `CLAUDE_PROJECT_DIR` is set (not verified) | Cleared, then only the allowlist (HOME, PATH, SHELL, USER, TMPDIR, LANG, etc.) + `env_vars` forwarding + the `env` table (tested; verified: `rmcp-client/src/utils.rs`) | `env_vars` lists the names that are referenced |
| MCP HTTP auth | `${VAR}` in `headers`; has `headersHelper` | `bearer_token_env_var`, `env_http_headers` (tested); when the variable is unset Codex does not connect to the server (tested); the `http_headers_helper` command prints JSON headers (tested; the helper gets only the allowlisted environment) | Use only the helper `secret-headers` |
| config rewrite | — | When Codex writes config.toml itself it drops comments, moves trailing comments and deletes unknown keys (tested: `codex mcp add`, `features enable`) | No comment blocks; ownership is recognised by command path |
| config layering | managed > command line > local > project > user; permission arrays merge across layers (verified: code.claude.com/docs/en/settings, "Settings precedence") | managed > `-c` > project `.codex/config.toml` (must be trusted) > profile > user > cloud > `/etc/codex`; no include (verified: `codex-rs/config/src/loader/README.md`) | Write only the user and repo scopes |
| when project config takes effect | Project `permissions.allow` waits until the folder is trusted; hooks do not wait (verified: permissions page) | `.codex/` loads only after `projects."<path>".trust_level = "trusted"` | doctor gives a WARN |
| allow rules and sandbox | `permissions.allow/ask/deny`, `Bash(command:*)` is equivalent to `Bash(command *)`; `sandbox.enabled` (verified: permissions and sandboxing pages) | `sandbox_mode`, `approval_policy`; Starlark `rules/*.rules` with `prefix_rule(pattern=…, decision=…)` (verified: learn.chatgpt.com/docs/agent-configuration/rules; tested: `codex execpolicy check`) | The doctor allow is written as `rules/loome.rules` |
| plugins | A plugin carries skills, subagents, hooks, MCP, LSP, etc.; marketplace `.claude-plugin/marketplace.json`; `enabledPlugins` (verified: code.claude.com/docs/en/plugins/overview) | `.codex-plugin/plugin.json` carries skills, hooks, MCP, apps; marketplace `.agents/plugins/marketplace.json`; installed into `~/.codex/plugins/cache/`; `[plugins."name@marketplace"] enabled` (verified: developers.openai.com/plugins/build/plugins) | No plugin distribution this time |
| settings file | JSON | TOML (config) + JSON (hooks) + Starlark (rules) | Each uses its own format |
| session resume (headless) | `claude -p --resume <id>` | `codex exec [flags] resume <id> -- <prompt>`; `-C`, `-m`, `--sandbox`, `--add-dir` go before `resume` (verified: `codex exec resume --help`, codex-cli 0.173.0) | Runner `build_argv` honours `resume_session_id` |
| quota data | Stream `rate_limit_event`, transcript `resetsAt` | `token_count` events in `$CODEX_HOME/sessions/**/rollout-*.jsonl` carry `rate_limits.primary/secondary` with `used_percent`, `window_minutes`, `resets_at` (tested: real local rollout, read-only) | Reader `adapters/codex/quota`; app-server `account/rateLimits/read` not used yet |

## Same capability on both sides, aligned

Skill links, the 6 common hook events, the hook format and how hooks are recognised, the allow for the read-only doctor, the two scopes (user and repo), and stateless recomputation (reinstalling leaves bytes unchanged, uninstall finds items again by marker).

## What Codex lacks or does differently

See "What Codex lacks or does differently" in [README.md](README.md).

## Not verified

- Whether Codex still scans user skills in `$CODEX_HOME/skills` (the docs do not list it; loome does not depend on it).
- The Codex hook trust hash: rewritten from `hook_hash` in `discovery.rs` and `version_for_toml` in `fingerprint.rs` and tested (including matcher and timeout), but it covers only command-type handlers; a Codex upgrade may change the algorithm.
- Whether Claude Code's stdio MCP servers inherit the whole environment (the docs do not say).
