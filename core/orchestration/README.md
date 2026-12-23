# orchestration

Host-neutral orchestration executor port (`D-1f62f793`; standard library only, no host-specific logic).

- `WorkerSpec`, `WorkerHandle`: host-neutral specification and handle for starting a supervised orchestration worker.
- `WorkerStatus`: tri-state liveness (`"live" | "exited" | "unverifiable"`), optional `os_pid`, `state`, `stage`, `error_code`, `worktree`, `stop_reason`, and `next`.
- `MailboxEvent`, `ExecutorPreflight`: structured inter-agent mailbox event and read-only preflight result.
- `OrchestrationExecutor`: protocol implemented by orchestration plugins under `adapters/<host>/orchestration/` (exclusive `orchestration` plugin port in `core/workflow/registry.py`).
- `OrchestrationError`, `UnsupportedRequest`: structured failure and read-only constraint refusal (`write_access=False` stays on `core/runner`).
