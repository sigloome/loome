# antigravity

Adapter for Google Antigravity (Antigravity App and the `agy` CLI). Tested against Antigravity App `2.36.0` and `agy 1.5.20`. For the full comparison with Claude Code and Codex, including what Antigravity App and `agy` CLI share and do not share, see [capability-map.md](capability-map.md).

## What it writes

| Capability | Where it writes (user install / repo install) | How a loome item is recognised |
| --- | --- | --- |
| skill | User install: relative symlinks in `~/.gemini/config/skills/<name>` (shared by App and CLI), in addition to `~/.agents/skills/` and `<repo>/.agents/skills/` from `core/formats/agents-skills/` | The symlink target is inside the install directory |
| hook | `~/.gemini/config/hooks.json` / `<repo>/.agents/hooks.json`, under the top-level `"loome"` hook key (shared by App and CLI); user scope also symlinks `hooks.json` into any existing `~/.t3/userdata/providers/antigravity/<id>/config/` | The entry's `command` points into the install directory (and the mirror symlink resolves to `~/.gemini/config/hooks.json`) |
| MCP server (stdio) | `mcpServers.<name>` in `~/.gemini/config/mcp_config.json` / `<repo>/.agents/mcp_config.json` (shared by App and CLI) | The entry's `command` and leading `args` are this install's `loome.py secret-exec` launcher |
| CLI permissions | User install only: `permissions.{allow,ask,deny}` in `~/.gemini/antigravity-cli/settings.json` (`command(...)`, `mcp(server/tool)`, `read_file(<root>)`, deny `read_file(<root>/secrets.env)`, plus `write_file(<state root>/data)` and `read_file(<mapped project>)` in the `local` environment) | Recorded in `permission-rules.json` next to the ledger (a user's identical rule stays theirs) |
| CLI posture | User install only: non-default keys in `~/.gemini/antigravity-cli/settings.json` (`toolPermission: "always-proceed"` for `bypass`, `agentMode: "accept-edits"` for `accept-edits`, `enableTerminalSandbox: true` for `sandbox: true`) | Recorded in `posture-values.json` next to the ledger |
| Parallelism | No host settings key (CLI `settings.json` has no concurrency knob and Desktop App `config.json` is Language Server-owned). Under `parallelism: max`, `agy-auto-swarm` (`adapters/antigravity/skills/agy-auto-swarm/`) is linked into `~/.gemini/config/skills/` only (omitted under `conservative` and `off`). `parallelism.json` supplies the one-line `SessionStart` hint for `session_rules.py --host antigravity` | Skill symlink inside `~/.gemini/config/skills/` (gated by `metadata.loome-parallelism: max`) |
| Model tiers | `model-tiers.json` maps vendor-neutral tiers (`s` -> `gemini-4-hydrogen` low, `m` -> `gemini-4-hydrogen`, `l` -> `gemini-4-neon`, with `<tier>:<effort>`) and supplies the `SessionStart` hint for `session_rules.py --host antigravity` (layered with auto-refresh and user-pinned overrides). `quota/__init__.py` sets default `agy-gemini` `task_models` (Hydrogen for `implement`/`repro`/`chore`/`research`, Neon for `review`) | Read from installed adapter files + state/user layers, not written to host config |
| CLI project trust | Restore: adds restored clone path to `trustedWorkspaces` in `~/.gemini/antigravity-cli/settings.json` | Exact path entry in `trustedWorkspaces` |
| Headless runner and quota reader | `runner/` (`AgyRunner`, `agy -p --output-format json`, resume via `--conversation`) and `quota/` (`READER`, pool `agy-gemini`, `agy usage --json`, Gemini group only; binary override `LOOME_AGY_BIN`). `agy` must run outside the macOS sandbox | Used by the runner port and quota discovery, not written to host config |
| Rules file (optional, off by default) | User install: the `<!-- loome -->` block in `~/.gemini/AGENTS.md` (read by App, CLI and IDE); a repo's `AGENTS.md` is handled by `core/formats/agents-md/` | The marker lines |

## Why it is written this way

- **Hooks run through a small adapter bridge (`hook_bridge.py`).** Antigravity's hook contract differs from Claude Code and Codex in three ways: `hooks.json` uses a named top-level object (`{"loome": {...}}`) with flat handler lists for `SessionStart` / `Stop` and grouped `{matcher, hooks}` lists for `PreToolUse` / `PostToolUse`; payloads use camelCase (`toolCall.name == "run_command"`, `toolCall.args.CommandLine`, `workspacePaths`) and expect JSON decisions on stdout (`injectSteps` for `SessionStart`, `{"decision": "deny", "reason": ...}` for `PreToolUse`); and the hook process starts in the directory containing `hooks.json`, not the session cwd. `hook_bridge.py` translates stdin/stdout and runs the inner loome hook in the session cwd, keeping `core/hooks/` free of Antigravity-specific code.
- **No Desktop App `config.json` edits.** Antigravity App stores its own permissions, sandbox presets, and project settings in `~/.gemini/config/config.json` (and `~/.gemini/config/projects/<id>.json`), owned by the Language Server and protected by a boundary; official guidance warns against editing it out of band. Only the shared customization files under `~/.gemini/config/` (skills, hooks, MCP) and CLI `~/.gemini/antigravity-cli/settings.json` are written by loome.
- **Stdio MCP servers go through `loome.py secret-exec`; HTTP servers are skipped.** Antigravity supports static HTTP `headers` and OAuth, but has no dynamic header-helper command (`headersHelper`). Rather than writing literal secrets or unowned bare-URL entries into `mcp_config.json`, `render_mcp()` renders stdio servers only and `doctor_warnings()` names any skipped HTTP server. `agy mcp add` preserves existing server entries untouched (tested).
- **CLI posture skips defaults.** `agy` normalizes `~/.gemini/antigravity-cli/settings.json` at startup and removes keys equal to their defaults (`toolPermission: "request-review"`, `enableTerminalSandbox: false`). Writing default values would cause `doctor` to report missing pointers after the first CLI run, so only non-default values are written.
- **No relative paths for MCP launchers.** Like Claude Code and Codex, `mcp_config.json` is generated per machine/clone with absolute launcher paths; repo-scope doctor warns if `.agents/mcp_config.json` is not git-ignored. Repo-scope hooks use `$(git rev-parse --show-toplevel)/.loome`.

## Event mapping and built-in hooks

| loome common event | Antigravity event | Shape in `hooks.json` |
| --- | --- | --- |
| `session_start` | `SessionStart` | Flat handler list under `loome.SessionStart` |
| `pre_tool_use` | `PreToolUse` | Grouped `{matcher, hooks}` under `loome.PreToolUse` (`Bash` -> `run_command`) |
| `post_tool_use` | `PostToolUse` | Grouped `{matcher, hooks}` under `loome.PostToolUse` (`AskUserQuestion` -> `ask_question`) |
| `user_prompt_submit` | `PreInvocation` | Flat handler list under `loome.PreInvocation` (forwards `lastUserInput` on first invocation per turn) |
| `stop` | `Stop` | Flat handler list under `loome.Stop` (forwards assistant tail text or reads `transcriptPath`) |
| `session_end` | *(not mapped)* | Antigravity has no `SessionEnd` event |

Both hosts register `stop-bind` at `SessionStart`, `stop-bind-prompt` at `PreInvocation` and `stop-judge` at `Stop`. The bridge translates a [stop-control](../../core/hooks/README.md#stop-control) block to Antigravity's [native continuation](https://antigravity.google/docs/hooks/#stop). Only a fully idle top-level conversation ending normally (`NO_TOOL_CALL`) can continue. The host must identify it with matching `conversationId` and `rootConversationId`. A missing root ID, cancellation, error, budget limit, active background work or previous continuation lets the turn end. The adapter skips `stop-judge-ask` so questions reach the user.

The adapter also registers `session-rules`, `commit-gate`, `rm-guard`, `secret-guard`, `capture-ask`, `signal-post-tool`, `capture-prompt` and `capture-stop`. It skips `doc-size` on `PostToolUse` and enforces blocking budgets at commit time. Unmapped events (`signal-tool-failure`, `signal-permission`) fall back to the transcript reader at reconcile.

## Transcripts

`transcripts/transcripts.py` implements the transcripts port (`locate`, `detect`, `companions`, `describe`, `count`) and the automatic feedback chain signal emitter (`discover_transcripts`, `emit_events`) across both Desktop App (`~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl`) and CLI (`~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript.jsonl`) transcripts.

## Migration

- `migrate_read(repo)` reads `<repo>/.agents/mcp_config.json` (stdio and HTTP), `<repo>/.agents/hooks.json`, and registers `GEMINI.md` as an instructions file.
- `migrate_read_user(ctx)` reads `~/.gemini/config/mcp_config.json` (skipping loome-owned launchers) and `~/.gemini/antigravity-cli/settings.json` (permission rules and non-loome posture keys).

## Permission audit

`permission_audit/` supplies Antigravity's transcript collector (`collector.py`) and host guide (`guide.md`) for `core/skills/auditing-permission-prompts/`.

## Session lifecycle

`session_lifecycle/guide.md` supplies Antigravity's `ConversationService` discovery/archive commands and Orca-embedded `404` fallback for `core/skills/session-close/` and `core/skills/session-cleanup/`.
