# Orca adapter

Adapter package for [Orca](https://github.com/sigloome/orca) implementing `D-4904b03c` ("loome as background management core; reuse external capabilities via adapters except the unified Workbench"):

- **Cockpit UI hosting unified Workbench** (`workbench/links.py`): opens a run's worktree (`orca worktree activate`) and launches the shared Workbench dashboard URL in an Orca browser tab (`orca tab create`).
- **Workbench Orca plugin** (`workbench-plugin/`): canonical Orca `trusted-worker` plugin (`orca-plugin.json`, `src/worker.ts`, `src/wb/`) that renders the loome Workbench inside Orca's sidebar and status bar. Load locally for development with `orca plugin dev load <path-to-loome>/adapters/orca/workbench-plugin` (see [workbench-plugin/README.md](workbench-plugin/README.md)).
- **Diff review** (`workbench/links.py`): opens git-changed diffs (`orca file open-changed --mode diff --focus`) or single-file diffs (`orca file diff --path ... --focus`) directly inside Orca.
- **Worktree metadata sync & adoption** (`worktree/sync.py`): binds loome issue/MR/title/status metadata onto Orca worktrees (`orca worktree set`, `orca reference add`) and lists/discovers manual Orca worktrees (`orca worktree list --json`) for adoption.
- **Browser verification executor** (`verify/browser.py`): delegates URL navigation, accessibility snapshot capture, and JS assertions to Orca's embedded browser CLI (`orca tab create|list|close`, `orca goto`, `orca snapshot`, `orca eval`).
- **Orchestration execution plugin** (`orchestration/executor.py`, `orchestration/seam.py`): implements the host-neutral `core.orchestration.port.OrchestrationExecutor` protocol (`orchestration` provider in `plugin.json`) via `orca orchestration ... --json --full`, `orca status --json`, and `orca agent installed --json`, plus the three-layer thin seam (`dispatch_item`, `collect_outcome`, `request_rework`) keeping governance & `observed_git` verification in loome while delegating runtime concurrency, quota/backoff, and worktree lifecycle to Orca.
- **Session lifecycle** (`session_lifecycle/guide.md`): host guide for `core/skills/session-close/` and `core/skills/session-cleanup/` (terminal vs chat identity, worker release semantics, bot chat scoping, and the `kind: "chat"` platform limit).

## Manifest

- `plugin.json`: declares `extensions.loome` with `id: "orca"`, `requires_core: ">=1,<2"`, `provides` for the `orchestration` exclusive port (`orchestration.executor:OrcaOrchestrationExecutor`), and adapter capability paths following `D-9e917fe7`.

## CLI requirements

All modules use the Python standard library only and shell out to the local `orca` CLI (override path with `orca_bin=` or `$ORCA_BIN`):

| Capability | Verified Orca CLI command |
| --- | --- |
| Activate worktree | `orca worktree activate --worktree <selector>` |
| Open changed diffs | `orca file open-changed --mode edit\|diff\|both --worktree <selector> [--focus]` |
| Open file diff | `orca file diff --path <path> [--staged] --worktree <selector> [--focus]` |
| Sync metadata | `orca worktree set --worktree <selector> [--display-name ...] [--gitlab-issue ...] [--gitlab-mr ...] [--issue ...] [--pr ...] [--linear-issue ...] [--comment ...] [--workspace-status ...] [--unread\|--read] --json` |
| Attach references | `orca reference add --worktree <selector> --url <url>... --json` |
| List worktrees | `orca worktree list [--repo <selector>] [--limit <n>] --json` |
| Open / create tab | `orca tab create --url <url> [--worktree <selector>] [--profile <id>] [--headless] [--focus] --json` |
| Navigate tab | `orca goto --url <url> [--worktree <selector>] [--page <id>] [--expect-url <url>] --json` |
| List / close tabs | `orca tab list [--worktree <selector\|all>] --json` / `orca tab close [--page <id>] [--worktree <selector>] --json` |
| Snapshot page | `orca snapshot [--interactive] [--compact] [--depth <n>] [--selector <css>] [--urls] [--delta\|--full] [--worktree <selector>] [--page <id>] --json` |
| Evaluate JS | `orca eval --expression <js> [--worktree <selector>] [--page <id>] [--expect-url <url>] --json` |
| Orchestration preflight | `orca status --environment <env> --json` and `orca agent installed --environment <env> --json` |
| Orchestration run / task | `orca orchestration run-create --objective <text> --environment <env> --json --full` / `task-create --run <id> (--spec <text> \| --spec-file -) [--task-title ...] [--deps <json>] --environment <env> --json --full` |
| Orchestration worker lifecycle | `orca orchestration worker-start ... --environment <env> [--on <server>] --json --full`, `worker-show`, `worker-read`, `worker-list`, `worker-stop`, `worker-abandon`, `worker-release` |
| Orchestration messaging | `orca orchestration send --to dispatch:<id> --subject <text> (--body <text> \| --body-file -) [--interrupt] --environment <env> --json --full` / `check [--run <id>] [--wait] [--peek] --environment <env> --json --full` |
