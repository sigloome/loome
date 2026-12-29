# Codex session-lifecycle guide

Host-specific details for `core/skills/session-close/` and `core/skills/session-cleanup/`.

## Session identity

- Environment variable: `$CODEX_THREAD_ID`.
- Record `$CODEX_THREAD_ID` up front so `session-cleanup` excludes the current thread and `session-close` targets only the current thread.

## Discovery (read-only)

- List and inspect Codex threads using bounded search without dumping raw rollout files:
  - When the `cross-agent-session-handoff` skill is installed, run:
    ```bash
    python3 -B <loome>/user/skills/cross-agent-session-handoff/scripts/find_sessions.py search --host codex --days 14 --limit 20
    ```
    and for unclear idle threads, inspect only a short digest:
    ```bash
    python3 -B <loome>/user/skills/cross-agent-session-handoff/scripts/find_sessions.py digest --host codex --session-id <id> --max-turns 4
    ```
  - Otherwise inspect bounded metadata/tail entries under `$CODEX_HOME/sessions/**/rollout-*.jsonl` (default `~/.codex`).

## Archive and close actions

- **Archive thread** (reversible via `codex unarchive <session-id>`):
  ```bash
  codex archive <session-id>
  ```
  Verify exit code `0` before claiming the thread was archived.
- **Inside an Orca terminal (`$ORCA_TERMINAL_HANDLE` set)**: after archiving the Codex thread (or verifying it is clean), also close the terminal tab/pane via `<loome>/adapters/orca/session_lifecycle/guide.md` (`orca terminal close`).

## Forbidden actions

- Never run `codex delete`.
- Never delete rollout files under `$CODEX_HOME/sessions/` or `archived_sessions/`, or delete task worktrees.
