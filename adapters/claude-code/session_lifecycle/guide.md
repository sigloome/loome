# Claude Code session-lifecycle guide

Host-specific details for `core/skills/session-close/` and `core/skills/session-cleanup/`, covering Claude Code CLI, background agents, and Desktop / IDE sessions.

## Discovery (read-only)

- **Background / agent sessions**:
  ```bash
  claude agents --json
  ```
  **Must** pass `--json`: invoking `claude agents` without `--json` in a non-TTY subprocess fails.
- **Session metadata & bounded inspection**:
  - Desktop/local session metadata lives under `~/Library/Application Support/Claude/claude-code-sessions/**/local_*.json` (`isArchived`, `cliSessionId`, `permissionMode`).
  - CLI transcripts live under `$CLAUDE_CONFIG_DIR/projects/` (default `~/.claude/projects/`). Read only bounded tails/summaries when completion is unclear; never dump raw `.jsonl` files.

## Close and stop actions

- **Inside an Orca terminal (`$ORCA_TERMINAL_HANDLE` set)**: close the terminal tab or pane via `<loome>/adapters/orca/session_lifecycle/guide.md` (`orca terminal close`).
- **Background session (`claude --bg`)**: stop via:
  ```bash
  claude stop <id>
  ```
  This stops the active background worker while keeping history for `claude --resume`. In `session-cleanup`, **ask for user confirmation before stopping a live running background agent** (`SL-6`).
- **Claude Desktop / VS Code / interactive CLI**: there is no programmatic CLI archive/close command for interactive Desktop or IDE tabs. Confirm clean status and report them under **Safe to close manually in UI** (or give the manual UI close note in `session-close`) with the exact session title/ID.

## Forbidden actions

- Never run `claude rm <id>` (deletes the session's worktree).
- Never run `claude purge` (deletes project session data).
