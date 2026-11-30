# Claude Code permission-audit guide

Host-specific details for `core/skills/auditing-permission-prompts/`.

## Data sources

| Source | Content |
| --- | --- |
| `~/Library/Logs/Claude/main*.log` | macOS desktop app emits (`Emitted tool permission request ...`) and user decisions (`once`/`always`/`deny`), with wait times |
| `~/Library/Application Support/Claude/claude-code-sessions/**/local_*.json` | Maps desktop session IDs to CLI session IDs, `isArchived`, and `permissionMode` |
| `$CLAUDE_CONFIG_DIR/projects/*/*.jsonl` (default `~/.claude/projects/`) and `<session>/subagents/*.jsonl` | Tool calls, results, CLI-only `permissionDecision` records, and `"continue"` nudges |
| `~/.claude/settings.json`, `.claude/settings.json`, `.claude/settings.local.json` | Active `permissions.{allow,ask,deny}` rules |

The UI reason shown in the dialog (e.g. `"expansion obfuscation"`) is not written to logs or transcripts; any UI reason the user pastes takes precedence.

## Built-in checks in bypass mode

In `bypassPermissions` mode, a Bash prompt comes from either an `ask` rule or a built-in safety check (nested shell syntax, `cd && git`, paths outside the working directory, protected paths `.claude/`, `.git/`, `.husky/`, `.mcp.json`, `~/.ssh`). Built-in safety checks cannot be disabled with allow rules — fix them by changing how commands are written in `AGENTS.md` or skills.

Note from 2026-11-28 bypass-mode tests: a lone heredoc, `cd $VAR`, `${...}`, `$(...)`, or multi-line command each triggered no prompt alone; prompts fired when several forms were combined. Always label inferred shell-syntax triggers as **"possible cause"**.

## Rule syntax and where changes belong

| Change kind | Syntax / target |
| --- | --- |
| Portable personal allow rule (Class A) | User's loome env repo (`environments/local.json`, rendered via `loome restore`), or `~/.claude/settings.json` (`Bash(<prefix>:*)`, `Edit(./<glob>)`, `mcp__<server>__<tool>`) |
| Team-shared allow/ask rule | Project `.loome/config/permissions.json` (rendered to `.claude/settings.json` or clone-local `.claude/settings.local.json`) |
| Machine-local path rule | `<repo>/.claude/settings.local.json` |
| Command-writing fix (Class B) | `AGENTS.md` / `<loome>/core/rules/shell-commands.md` / relevant skill |

After user confirmation, apply Claude settings edits through the `update-config` skill (or update the loome env repo and run `loome restore` so changes stay portable). Precedence is `deny > ask > allow`.

## Relation to built-in `fewer-permission-prompts`

Claude Code's built-in `fewer-permission-prompts` targets default permission mode and only adds allowlist rules for read-only commands; in bypass mode it finds almost nothing. This audit covers bypass-mode triggers, ask rules, and `"continue"` nudges as well.
