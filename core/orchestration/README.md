# orchestration

Host-neutral orchestration executor port, local default, and plugin resolver (`D-1f62f793`; standard library only, no host-specific logic).

- `port.py`: `OrchestrationExecutor` protocol, `WorkerSpec`, `WorkerHandle`, `WorkerStatus` (tri-state liveness `"live" | "exited" | "unverifiable"`), `MailboxEvent`, `ExecutorPreflight`, `OrchestrationError`, and `UnsupportedRequest` (`write_access=False` stays on `core/runner` when a launcher/plugin cannot enforce read-only tools).
- `local.py`: `LocalOrchestrationExecutor` (`host = "local"`), pure-stdlib local executor built on `core/workflow` (`RunStore` at `<state-root>/orchestration/runs.db`, `liveness`, `wake`, `worktree_state`, intra-run task DAGs, and stop/abandon/release custody separation) with zero external host daemon dependency. Requires an explicit `launcher` to start workers (`no_launcher` otherwise) and explicit `supports_read_only=True` for `write_access=False`.
- `resolver.py`: `resolve_backend_id(...)` and `resolve_executor(...)` resolve the active `"orchestration"` exclusive port provider via `plugins.providers.orchestration` (`core/workflow/plugins.py`), falling back to `LocalOrchestrationExecutor` when no external provider is selected or enabled.
