"""Workflow port contracts for `sysmon` and `scheduling` exclusive ports (standard library only).

Plugins register under `"sysmon"` or `"scheduling"` in `core/workflow/registry.py` (`EXCLUSIVE_PORTS`)
and export a provider object satisfying the corresponding `typing.Protocol`. Core names no specific
OS or adapter implementation; concrete providers live under `adapters/`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable


@runtime_checkable
class SysmonProvider(Protocol):
    """Host system resource monitoring provider (`sysmon` exclusive port)."""

    plugin_id: str

    def collect_sample(
        self,
        state_root: Path | str,
        *,
        active_runs: list[dict[str, Any]] | None = None,
        admission: Mapping[str, Any] | None = None,
        cfg: Mapping[str, Any] | None = None,
        now_s: float | None = None,
        emit_signals: bool = False,
    ) -> dict[str, Any]: ...

    def snapshot(
        self,
        state_root: Path | str,
        *,
        active_runs: list[dict[str, Any]] | None = None,
        admission: Mapping[str, Any] | None = None,
        cfg: Mapping[str, Any] | None = None,
        now_s: float | None = None,
        refresh: bool = True,
    ) -> dict[str, Any]: ...

    def load_history(
        self,
        state_root: Path | str,
        *,
        limit: int | None = None,
        max_age_s: float | None = None,
        now_s: float | None = None,
    ) -> list[dict[str, Any]]: ...

    def summarize(
        self,
        state_root: Path | str,
        *,
        max_age_s: float | None = None,
        now_s: float | None = None,
    ) -> dict[str, Any]: ...

    def evaluate_anomalies(
        self,
        history: list[dict[str, Any]],
        cfg: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class SchedulingProvider(Protocol):
    """Read-only scheduling capability provider (`scheduling` exclusive port).

    Exposes scheduling history, per-run memory usage records, slot-sizing explanations/state,
    and active autopilot config snapshots without mutating runtime state.
    """

    plugin_id: str

    def load_history(
        self,
        state_root: Path | str,
        *,
        window_min: int | None = None,
        now: Any = None,
    ) -> list[dict[str, Any]]: ...

    def summarize_history(
        self,
        state_root: Path | str,
        *,
        window_min: int = 1440,
        now: Any = None,
        export_records: bool = False,
        limit: int | None = None,
    ) -> dict[str, Any]: ...

    def load_run_usage(
        self,
        state_root: Path | str,
        *,
        kind: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]: ...

    def slot_sizing_state(
        self,
        state_root: Path | str,
        *,
        config: dict[str, Any] | None = None,
        readings: dict[str, Any] | None = None,
        quota_cap: int | None = None,
    ) -> dict[str, Any]: ...

    def active_config(self, state_root: Path | str) -> dict[str, Any]: ...
