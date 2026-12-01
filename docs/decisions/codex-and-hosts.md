# Decisions: Codex and host adapters

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first.

## 2026-12-01 (personal main branch: sync and push automatically via `delivery.py personal-main`)

Labels: type=process, scope=loome

After a colleague hit `not our ref` fetching submodule commits that sat only on four local unmerged feature branches, the user asked why they were split across branches and required the personal main branch to sync their work together and push automatically in the harness (quoted verbatim below).

- **Auto-push personal main branch by default:** In repositories whose upstream `main`/`master` is controlled by others, integrating verified work into `<prefix>/<user>/master` (default `loome/<user>/master`) rebuilds the branch from upstream main plus unmerged local branches (`merge --no-ff`) and **pushes it automatically** with `--force-with-lease`, with no per-time asking (superseding the "merging is not pushing" restriction for `<prefix>/<user>/master` in `development-process.md`; shared upstream branches still follow `core/rules/asking-the-user.md`). Opt out with `--no-push` or `"personal_main": {"push": false}` / `"sync": {"push": false}` in `~/.loome/config/loome.json`.
- **Runnable CLI (`delivery.py personal-main <status|sync>`):** Added `core/delivery-workflow/personal_main.py` and wired `delivery.py personal-main status` (read-only) and `delivery.py personal-main sync` (rebuilds inside a temporary detached worktree so shared checkouts and active agent worktrees are untouched, deduplicates subsumed ancestor/same-commit branches, validates the 3-segment `<prefix>/<user>/master` target name, and pushes with `--force-with-lease`). Allowed by default in `core/permissions.json` while keeping raw `git push --force-with-lease` denied.
- **Always-on visibility:** Added a concise personal-main sync/auto-push sentence to `core/router.md` and `core/rules/asking-the-user.md` so every session receives it within the hook budget.

### 用户原话

> why are they in different branches, I'd like there is a main user branch sync my work together and push automatically, this should have been in the harness, check it and add it if it doesn't exist. then do it

## 2026-12-01 (personal main rule: "under control" means controlled by others)

Labels: type=process, scope=loome

Resolves P5(b) from "2026-11-30 (personal main branch: prefix `loome/<user>/master`, rebuilt on each sync)" below:

- **"Under control"** in the 2026-11-28 personal-main rule means **controlled by others / protected by MR rules**. Shared business repositories whose `main`/`master` requires MR review or maintainer permissions integrate verified branches into `<prefix>/<user>/master` (default `loome/<user>/master`); repositories whose main branch the user controls directly (such as `loome` and `loome-workspace`) merge verified branches straight into `main`.

### 用户原话

On reading "under control" as "controlled by others / protected by MR rules":

> I mean this one

## 2026-11-30 (personal main branch: prefix `loome/<user>/master`, rebuilt on each sync)

Labels: type=process, scope=loome

Corrects the agent's reading in "2026-11-28 (Codex hook trust, bot manifest pin, branch merging)" below, which wrote `<user>/master` instead of what the user decided on 2026-11-27 (recorded in workspace `project/research/harness-skills-framework/provenance.md` §1.5).

- **Naming:** `<prefix>/<user>/master`, with default prefix `loome` (`loome/<user>/master`); `<prefix>` is configurable per repo in `.loome/config/`, and `<user>` is the user's username as defined by project rules (e.g. DingTalk email prefix). Session branches follow `<prefix>/<user>/<feature>`.
- **Sync behaviour:** rebuilt on each sync from `origin/<main>` plus unmerged session branches (`merge --no-ff` of each unmerged session branch onto fresh `origin/<main>`, pushed with `--force-with-lease`), rather than accumulating merges. Conflicts are resolved once on the session branch when rebasing onto upstream main.
- **Workflow doc updated:** `core/skills/following-development-process/references/development-process.md` now specifies `<prefix>/<username>/master` (default `loome/<username>/master`) and rebuild-on-sync. The automated rebuild/archive/SHA-reconciliation script remains part of provenance (N1).
- **P5(b) status:** Confirmed 2026-12-01 above ("controlled by others / protected by MR rules").

## 2026-11-30 (Antigravity adapter)

Labels: type=technical, scope=loome

Based on Antigravity App `2.36.0`, `agy` CLI `1.5.20` tests (with a fake `HOME`), and official docs at `antigravity.google/docs/*.md`; the full comparison and App/CLI split are in `adapters/antigravity/capability-map.md`. Agent-decided design details under the "when to ask" rubric, implementing the user's decision to run ongoing work in Antigravity with loome configured automatically.

- **Shared vs. CLI-only config split.** Antigravity App and `agy` CLI share `~/.gemini/config/{skills,hooks.json,mcp_config.json}`, `~/.gemini/AGENTS.md`, and workspace `.agents/{skills,hooks.json,mcp_config.json}`. Permissions, posture, sandbox settings, and workspace trust are **not** shared: the CLI reads `~/.gemini/antigravity-cli/settings.json` (plain `0600` JSON, user-scope only), whereas the App stores settings in `~/.gemini/config/config.json` (owned by the Language Server and protected by a boundary; official guidance forbids hand-editing it). loome writes the shared customization files and CLI `settings.json`, and never touches `~/.gemini/config/config.json`.
- **Skills.** Repo scope uses the shared `.agents/skills/` (`uses-format: agents-skills`). User scope additionally links `~/.gemini/config/skills/` (the documented cross-surface global folder shared by App, CLI, and IDE); Antigravity deduplicates skills by resolved path.
- **Hooks through an adapter bridge (`adapters/antigravity/hook_bridge.py`).** Antigravity's `hooks.json` uses named top-level objects (`{"loome": {...}}`), flat handler lists for `SessionStart`/`Stop`, grouped `{matcher, hooks}` lists for `PreToolUse`/`PostToolUse`, camelCase payloads (`toolCall.name == "run_command"`, `toolCall.args.CommandLine`, `workspacePaths`), stdout JSON decisions (`injectSteps`, `decision`/`reason`), and runs hooks in the directory containing `hooks.json` rather than the session cwd. Rather than putting Antigravity logic into `core/hooks/`, `pointers.py` lets a `hook-host` adapter module provide an optional `render_hook(hook, event, ctx)`, and `adapters/antigravity/adapter.py` wraps each hook in `hook_bridge.py`.
- **Built-in hooks and unmapped events.** Antigravity registers `session-rules` (`SessionStart`, delivering loome's always-on rules plus team rules in project and mapped business repos), `commit-gate` (`PreToolUse`, `run_command`), and `rm-guard` (`PreToolUse`, `run_command`). `doc-size` (`PostToolUse`) is skipped because Antigravity `PostToolUse` expects `{}` and has no agent feedback channel (`commit-gate` still enforces doc-size BLOCK budgets at commit). `user_prompt_submit` (`PreInvocation` fires before every model call in a turn, not once per prompt) and `session_end` (no counterpart) are left unmapped.
- **MCP servers.** Stdio servers render into `~/.gemini/config/mcp_config.json` (user) and `<repo>/.agents/mcp_config.json` (repo/clone) through `loome.py secret-exec`, recognised by launcher command only (`agy mcp add` leaves existing entries untouched). HTTP servers are skipped because Antigravity has no dynamic `headersHelper` and loome never writes literal secrets or unowned bare-URL entries; `doctor` warns about any skipped HTTP servers.
- **CLI permissions, posture, and trust.** User scope renders `permissions.{allow,ask,deny}` (`command(<words>)`, `mcp(<server>/<tool>)`, `read_file(<root>)`, deny `read_file(<root>/secrets.env)`, plus `write_file(<state root>/data)` and `read_file(<mapped project>)` in `local`) and non-default posture keys (`bypass` -> `toolPermission: "always-proceed"`, `accept-edits` -> `agentMode: "accept-edits"`, `sandbox: true` -> `enableTerminalSandbox: true`) into `~/.gemini/antigravity-cli/settings.json`. Defaults (`toolPermission: "request-review"`, `enableTerminalSandbox: false`) are omitted because `agy` strips default keys on startup; `network` has no boolean toggle. `trust_project()` adds restored clones to `trustedWorkspaces`.
- **Optional `AGENTS.md` block.** Off by default (`agents_md: true` in `config/loome.json`), user scope writes `~/.gemini/AGENTS.md` (read by App, CLI, and IDE); repo scope uses `core/formats/agents-md/`.

### 用户原话

（来自主协调会话 `e769928d-1edb-4558-8723-dde8499d1bcc`；随后由任务 01 简报转达 “tell agy to fix it”）

> so what are the thing should resume, tell agy desktop to continue in the loome workspace in separate sessions

> use agy desktop instead of claude

## 2026-11-29 (Codex: the local profile is the default)

Labels: type=product, scope=loome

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

Labels: type=product, scope=loome

- loome marks its own Codex hooks as trusted at install time, so cloud and other unattended environments don't stall on a hook-review prompt.
- The bot manifest is pinned at deploy time (deploy is the bot's review step).
- Finished, verified branches are merged automatically. When the repository's real main branch is controlled by others, work integrates into a personal main branch by default. 〔Agent's reading: personal main = `<prefix>/<user>/master`, default `loome/<user>/master`, rebuilt on each sync per the 2026-11-27 provenance decision; corrected 2026-11-30 from `<user>/master` above and written into the development workflow.〕

### 用户原话

> I think we should trust it because there is a situation where we run in a cloud environment, and it's not easy to approve it

> Yeah, I think we should merge branches automatically. After it's done, we may have a personal main branch by default if the real main branch of the repository is under control. I don't know if this is in the current development workflow in the workspace. If not, you should add it

On pinning the bot manifest at deploy:

> Yes

## 2026-11-27 (Codex adapter)

Labels: type=technical, scope=loome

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
