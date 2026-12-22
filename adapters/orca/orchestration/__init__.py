"""Orca orchestration executor plugin package (`adapters/orca/orchestration/`)."""

from .executor import (
    DEFAULT_TIMEOUT,
    OrcaOrchestrationExecutor,
    is_available,
    resolve_orca_bin,
)
from .seam import (
    DispatchPointer,
    HandoffOutcome,
    collect_outcome,
    dispatch_item,
    observe_git,
    render_spec_markdown,
    request_rework,
)

__all__ = [
    "DEFAULT_TIMEOUT",
    "DispatchPointer",
    "HandoffOutcome",
    "OrcaOrchestrationExecutor",
    "collect_outcome",
    "dispatch_item",
    "is_available",
    "observe_git",
    "render_spec_markdown",
    "request_rework",
    "resolve_orca_bin",
]
