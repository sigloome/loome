"""Host-neutral orchestration executor port contract (standard library only; no host-specific logic)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, Sequence, runtime_checkable

LIVENESS_STATES = ("live", "exited", "unverifiable")


class OrchestrationError(RuntimeError):
    """An orchestration executor call failed."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "orchestration_error",
        retryable: bool = False,
        detail: dict[str, Any] | None = None,
        dispatch_id: str | None = None,
        residual_resources: Sequence[dict[str, Any]] = (),
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.detail = dict(detail) if detail is not None else {}
        self.dispatch_id = dispatch_id
        self.residual_resources = [dict(r) for r in residual_resources if isinstance(r, dict)]


class UnsupportedRequest(OrchestrationError, ValueError):
    """The orchestration executor cannot enforce a required constraint. No worker was started."""

    def __init__(self, message: str, *, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message, code="unsupported_request", retryable=False, detail=detail)


@dataclass(frozen=True)
class WorkerSpec:
    """Host-neutral specification for starting a supervised orchestration worker."""

    prompt: str = ""
    task_id: str | None = None
    run_id: str | None = None
    title: str | None = None
    deps: tuple[str, ...] = ()
    parent_task_id: str | None = None
    agent: str = ""
    model: str = ""
    effort: str = ""
    worktree: Path | str | None = None
    repo: str | None = None
    base_branch: str | None = None
    name: str | None = None
    display_name: str | None = None
    comment: str | None = None
    environment: str | None = None
    placement: str | None = None  # optional remote worker placement selector
    keep_open: bool = False
    write_access: bool = True
    setup: str | None = None
    terminal: str | None = None
    from_handle: str | None = None
    retry_of: str | None = None
    timeout_ms: int | None = None


@dataclass(frozen=True)
class WorkerHandle:
    """Handle returned when an orchestration worker starts or accepts a follow-up."""

    dispatch_id: str
    run_id: str | None = None
    task_id: str | None = None
    worktree: str | None = None
    terminal: str | None = None
    agent: str = ""
    environment: str = "local"
    placement: str | None = None
    state: str = ""
    receipt_mode: str = ""  # e.g. started_fresh, follow_up, reopened
    next: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WorkerStatus:
    """Observed state and liveness of an orchestration worker dispatch."""

    dispatch_id: str
    liveness: str = "unverifiable"  # "live" | "exited" | "unverifiable"
    os_pid: int | None = None
    state: str = ""
    stage: str = ""
    error_code: str = ""
    run_id: str | None = None
    task_id: str | None = None
    worktree: str | None = None
    terminal: str | None = None
    terminal_state: str = ""
    stop_reason: str = ""
    next: str = ""
    agent_wait: dict[str, Any] | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.liveness not in LIVENESS_STATES:
            raise ValueError(
                f"invalid liveness {self.liveness!r}; expected one of {', '.join(LIVENESS_STATES)}"
            )


@dataclass(frozen=True)
class MailboxEvent:
    """Structured message delivered to a coordinator or worker orchestration mailbox."""

    event_id: str = ""
    event_type: str = ""
    run_id: str | None = None
    task_id: str | None = None
    dispatch_id: str | None = None
    subject: str = ""
    body: str = ""
    outcome: str = ""
    sender: str = ""
    created_at: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutorPreflight:
    """Read-only readiness check before starting orchestration runs or workers."""

    ok: bool = True
    kind: str = "config"  # "config" | "transient"
    cause: str = ""
    agent: str | None = None
    agent_installed: bool | None = None
    installed_agents: tuple[str, ...] = ()
    environment: str = "local"
    runtime_state: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class OrchestrationExecutor(Protocol):
    """Protocol implemented by orchestration executor adapters under `adapters/<host>/orchestration/`."""

    host: str

    def preflight(self, agent: str | None = None, environment: str | None = None) -> ExecutorPreflight: ...

    def create_run(
        self,
        objective: str,
        environment: str | None = None,
        *,
        from_handle: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]: ...

    def create_task(
        self,
        run_id: str,
        spec: str,
        deps: Sequence[str] = (),
        title: str | None = None,
        *,
        from_handle: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]: ...

    def start_worker(self, spec: WorkerSpec, *, request_id: str | None = None) -> WorkerHandle: ...

    def show_worker(self, dispatch_id: str) -> WorkerStatus: ...

    def read_worker(self, dispatch_id: str, limit: int | None = None) -> dict[str, Any]: ...

    def list_workers(self, run_id: str | None = None) -> list[WorkerStatus]: ...

    def send_message(
        self,
        dispatch_id: str,
        subject: str,
        body: str,
        interrupt: bool = False,
        *,
        request_id: str | None = None,
    ) -> dict[str, Any]: ...

    def check_mailbox(
        self, run_id: str | None = None, wait: bool = False, peek: bool = False
    ) -> list[MailboxEvent]: ...

    def stop_worker(self, dispatch_id: str, *, request_id: str | None = None) -> WorkerStatus: ...

    def abandon_worker(self, dispatch_id: str, *, request_id: str | None = None) -> WorkerStatus: ...

    def release_worker(self, dispatch_id: str, *, request_id: str | None = None) -> WorkerStatus: ...


@runtime_checkable
class IdempotentOrchestrationExecutor(OrchestrationExecutor, Protocol):
    """Optional extension of `OrchestrationExecutor` supporting `request_id` status lookup."""

    def show_request(self, request_id: str) -> dict[str, Any] | None: ...
