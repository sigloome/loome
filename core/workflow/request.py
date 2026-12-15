"""Channel-driven request workflow: receive -> authorize -> route -> prepare -> run -> polish -> sanitize -> send -> record."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .run_store import RunStore

STEPS = (
    "receive",
    "authorize",
    "route",
    "prepare",
    "run",
    "polish",
    "sanitize",
    "send",
    "record",
)


@dataclass
class WorkflowContext:
    """Mutable state passed through the request workflow steps."""

    run_id: str
    channel: str
    conversation_id: str
    actor_id: str
    mode: str | None = None
    projects: list[str] = field(default_factory=list)
    model: str | None = None
    draft: str = ""
    reply: str = ""
    session_id: str | None = None
    transcript_path: str | None = None
    cost_usd: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class RequestWorkflow:
    """Executes the ordered request workflow, recording every step in RunStore."""

    def __init__(
        self,
        store: RunStore,
        handlers: dict[str, Callable[[WorkflowContext], Any]],
    ) -> None:
        unknown = sorted(set(handlers) - set(STEPS))
        if unknown:
            raise ValueError(f"unknown workflow steps: {', '.join(unknown)}")
        self.store = store
        self.handlers = dict(handlers)

    def execute(
        self,
        ctx: WorkflowContext,
        start_from: str = "receive",
    ) -> WorkflowContext:
        if start_from not in STEPS:
            raise ValueError(f"unknown start step {start_from!r}")
        self.store.open_run(
            ctx.run_id,
            ctx.channel,
            ctx.conversation_id,
            ctx.actor_id,
            mode=ctx.mode,
            projects=ctx.projects,
            model=ctx.model,
        )
        self._execute_steps(ctx, start_from, owns_run=True)
        self.store.finish_run(ctx.run_id, "done")
        return ctx

    def execute_steps(self, ctx: WorkflowContext, start_from: str) -> None:
        """Run handlers inside an existing admission. Its caller owns opening and closing the run."""
        self._execute_steps(ctx, start_from, owns_run=False)

    def _execute_steps(self, ctx: WorkflowContext, start_from: str, *, owns_run: bool) -> None:
        start_idx = STEPS.index(start_from)
        for step in STEPS[start_idx:]:
            handler = self.handlers.get(step)
            if handler is None:
                continue
            row_id = self.store.start_step(ctx.run_id, step)
            try:
                handler(ctx)
            except Exception as exc:
                retryable = bool(getattr(exc, "retryable", False))
                code = str(getattr(exc, "code", type(exc).__name__))
                self.store.fail_step(ctx.run_id, row_id, code, str(exc), retryable=retryable,
                                     fail_run=owns_run)
                raise
            if ctx.mode or ctx.projects or ctx.model:
                self.store.update_metadata(
                    ctx.run_id,
                    mode=ctx.mode,
                    projects=ctx.projects or None,
                    model=ctx.model,
                )
            if ctx.session_id or ctx.transcript_path or ctx.cost_usd is not None:
                self.store.record_session(
                    ctx.run_id,
                    session_id=ctx.session_id,
                    transcript_path=ctx.transcript_path,
                    cost_usd=ctx.cost_usd,
                )
            self.store.finish_step(row_id)
