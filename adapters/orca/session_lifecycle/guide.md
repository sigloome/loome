# Orca session-lifecycle guide

Host-specific details for `core/skills/session-close/` and `core/skills/session-cleanup/`.

## Session identity

- Environment variables: `$ORCA_AGENT_SESSION_ID`, `$ORCA_TERMINAL_HANDLE`.
- Inspect the current session's kind before deciding how to close it:
  ```bash
  orca agent show "$ORCA_AGENT_SESSION_ID" --json
  ```
  Check `result.kind` (`"terminal"` vs `"chat"`). `orca agent show` returns `orcaSessionId`, `kind`, and `places`.

## Discovery (read-only)

| Target | Command | Notes |
| --- | --- | --- |
| Open agent chats & terminals | `orca agent list --json` | Inspect `result.agents[]`: `orcaSessionId`, `kind`, `agent`, `state`, `mainAgentState`, `title`, `workspace`, `lastAssistantMessage`, `updatedAt` |
| Open terminal panes & tab layout | `orca terminal list --include-visual-layouts --json` | Add `--worktree current` when scoping to the current worktree; inspect `result.terminals[].handle` and whether multiple live panes share one tab |
| Orchestration workers | `orca orchestration worker-list --json` | Inspect `dispatchId` and `terminalState`: `"reclaimable"` indicates a settled supervised worker with an owned terminal; `"retained"` has **no** owned terminal resource |
| Bot chats | `orca bot chats [--bot <name>] --json` | Bare `orca bot chats --json` works inside a bot's own chat and fails with `invalid_argument` outside one; pass `--bot <name>` when querying a bot from a regular session (only when `~/.orca/bots/<name>` exists) |
| Bounded session digest | `orca agent read <orcaSessionId> --json` | Use only when completion state is unclear from metadata; never dump raw multi-MB logs |

## Close and release actions (verified)

Verify exit code `0` and JSON success before reporting any other session or worker as closed or released.

- **Terminal session (`kind == "terminal"` or `$ORCA_TERMINAL_HANDLE` set)**:
  - Check `orca terminal list --include-visual-layouts --json` to see if other live panes share the same tab.
  - **Self-close warning**: invoking `orca terminal close --terminal "$ORCA_TERMINAL_HANDLE"` terminates the current terminal process immediately, so emit your clean summary **before** running self-close on `$ORCA_TERMINAL_HANDLE` and do not rely on post-close exit-code reporting for self-close.
  - No other live pane shares the tab:
    ```bash
    orca terminal close --terminal <handle> --tab --json
    ```
  - Other live panes share the tab (omit `--tab` so only this pane closes):
    ```bash
    orca terminal close --terminal <handle> --json
    ```
- **Settled orchestration worker (`terminalState: "reclaimable"`)**:
  ```bash
  orca orchestration worker-release --dispatch <dispatch_id> --json
  ```
  Only workers with `terminalState: "reclaimable"` own a terminal resource that needs releasing (note: runtimes advertising `orchestration.worker-auto-release.v1` also auto-release them after ~2 minutes). Workers with `terminalState: "retained"` have **no** owned terminal resource (`worker-release` is a no-op, and unknown dispatches exit `1` with `release_unknown`).
- **Idle bot chats** (when `~/.orca/bots/<name>` exists):
  ```bash
  orca bot chats close <chat-id>... --bot <name> --json
  ```

## Verified platform limit for `kind: "chat"`

- The `orca` CLI has **no** `chat close` command across all subcommands, and Orca's embedded Antigravity chat runtime returns HTTP `404` on `ConversationService`.
- Never fabricate or claim programmatic closure of a regular Orca chat tab (`kind: "chat"`). When a regular Orca chat session passes all checks, list it under **Safe to close manually in UI** with its exact `title` and `workspace` so the user can close the tab (`×` / `Cmd+W`).

## Forbidden actions

- Never run `orca worktree rm` or `git worktree remove`.
- Never use `orca computer` / GUI automation or send blind `Cmd+W` hotkeys (focus may have moved to another tab or window).
