# Decisions: Codex and host adapters

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first.

## 2026-11-29 (Codex: the local profile is the default)

- **On the owner's machine the `local` Codex profile applies without `-p local`.** This settles the question recorded under "fewer prompts on loome's own files" below: Codex record writes failed inside the sandbox and then asked for escalation.
- **Codex 0.163 has no default-profile setting.** A top-level `profile = "local"` makes Codex refuse to start ("legacy `profile = …` config is no longer supported; use `--profile local` with `local.config.toml` instead", checked with `codex debug prompt-input` in a fake CODEX_HOME), and `-p` is the only selector. So while `local` is the restored environment, restore writes the local profile's values into the base `$CODEX_HOME/config.toml` as well as into `local.config.toml`: `approval_policy`, `sandbox_mode`, `sandbox_workspace_write.network_access`, and the sandbox writable root for loome's store, `<state root>/data`.
  - **Recognising the values:** each value is a single TOML key, recognised through the install's posture record. A value the user already has with the same setting stays theirs. A different one is a conflict, never overwritten.
  - **Removal:** restoring another environment, or uninstalling, removes them. So bot and cloud never get the writable root or the loosened values.
  - **Check:** real Codex reads the result, and the writable roots it reports include the data directory.
- **The writable root is in the `local` profile only,** because only `local` may loosen the posture. It is there even when the person sets no posture, since record writes need it. Restore creates the directory, since the sandbox can't create it under a parent that isn't writable. The path is the state root at restore time: a session run with a different `LOOME_STATE_ROOT` needs another restore.
- **A config loome can't edit safely is a conflict.** The installer simulates every key write on the file before writing; if the result wouldn't parse (for example the user's `sandbox_workspace_write` is an inline table), nothing in that file is changed and the conflict is reported.

### 用户原话

（经 skill-system 会话转达；问题是 Codex 的记录写入被沙箱拦下后要不要、在哪里放行 loome 的数据目录）

> Local profile as default

## 2026-11-28 (Codex hook trust, bot manifest pin, branch merging)

- loome marks its own Codex hooks as trusted at install time, so cloud and other unattended environments don't stall on a hook-review prompt.
- The bot manifest is pinned at deploy time (deploy is the bot's review step).
- Finished, verified branches are merged automatically. When the repository's real main branch is controlled by others, work integrates into a personal main branch by default. 〔Agent's reading: personal main = the `<user>/master` style branch from the provenance proposal; to be written into the development workflow.〕

### 用户原话

> I think we should trust it because there is a situation where we run in a cloud environment, and it's not easy to approve it

> Yeah, I think we should merge branches automatically. After it's done, we may have a personal main branch by default if the real main branch of the repository is under control. I don't know if this is in the current development workflow in the workspace. If not, you should add it

On pinning the bot manifest at deploy:

> Yes

## 2026-11-27 (Codex adapter)

Based on codex-cli 0.163.0 tests and Codex's docs and source; the comparison is in `adapters/codex/capability-map.md`. Agent-decided under the "when to ask" rubric unless noted.

- **Skills need no Codex pointer.** Codex reads `~/.agents/skills` and `<repo>/.agents/skills`, which `core/formats/agents-skills/` already links (`codex debug prompt-input` lists loome's skill). Install checks that a skill's frontmatter `name` equals its directory name, since hosts match the link name.
- **Hooks are declared once and mapped per host.** Any package declares `hook` with a common event; each host adapter declares `hook-host` (file, event map, how its shell refers to the install root). All six common events exist under the same names in Claude Code and Codex. Codex hooks go to `$CODEX_HOME/hooks.json` or `.codex/hooks.json`, not to `[hooks]` in config.toml.
- **Hook trust** follows "2026-11-28 (Codex hook trust, …)": install writes trust records for loome's own hooks in the user's config.toml, reimplementing codex-rs 0.163's hash, as stateless pointers. A user's own hook keeps its record, re-keyed when loome's entries move or go; a user's `enabled = false` on a loome hook is kept.
- **config.toml gets no comment block and has no include.** Codex's own writes drop comments, move the trailing comment and drop unknown keys; `-p` profiles need a flag on every run. loome appends its MCP tables and claims them only by their launcher command, so they survive Codex's rewrites.
- **Connectors come from the neutral `config/connectors.json`** of the install in use (secrets only as `{"secret": NAME}`, `bearer_secret` for HTTP). Merging layers into it is restore's job. Rendering connectors for Claude Code waits: the user scope would mean writing `~/.claude.json`.
- **Codex gets secrets per server.** Each stdio server starts through `loome.py secret-exec NAME… [--env VAR=NAME] [--cwd DIR] -- CMD`; `env_vars` lists the names as an environment fallback. HTTP secrets go only through `http_headers_helper` (`loome.py secret-headers`): when a `bearer_token_env_var` is unset Codex skips the server and the helper never runs, so HTTP has no environment fallback. Literal secret-looking values, `--token x`-style arguments and credentials in URLs are refused at install.
- **Resolvers are pluggable**, default `["dotenv", "env"]`: `dotenv` reads the 0600 `~/.loome/secrets.env` (refused if wider), `{"command": [argv]}` runs `argv + [NAME]` (Keychain, 1Password). Configured in `config/loome.json` `secrets.resolvers`. The helpers live in `install/loome_install/secrets.py` until there is a proper `loome` entry point.
- **TOML edits are conservative.** A table that is already right stays in place; user comments and CRLF are kept; the whole result is simulated and parsed before writing, and an invalid result leaves the file untouched even with `--skip-conflicts`; keys a user added to a loome table block the install instead of being dropped.
- **No relative paths for Codex.** Codex starts servers, header helpers and hooks in the session cwd and has no project-dir variable. config.toml is generated per clone and never committed, so MCP launchers use absolute paths; repo-scope hooks use `$(git rev-parse --show-toplevel)/.loome/…` (Claude: `$CLAUDE_PROJECT_DIR/.loome`).
- **The doctor allow rule** is a generated `rules/loome.rules` `prefix_rule`, matching Claude's `Bash(python3 {loome}/install/loome.py doctor:*)`.
- **User-scope Codex pointers follow `CODEX_HOME`** (default `~/.codex`); changing it needs a reinstall.
