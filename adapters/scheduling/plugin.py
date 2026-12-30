"""Read-only `scheduling` port adapter (standard library only).

Wraps `core/workflow/scheduling_history.py`, `core/workflow/slot_sizing.py`, and
`core/workflow/autopilot_config.py` behind the `SchedulingProvider` protocol so dependent
plugins (such as `scheduling-tuner`) consume scheduling history, run usage, slot-sizing
explanations/state, and active autopilot config snapshots through the `scheduling` exclusive port.
"""

from __future__ import annotations

import copy
import json
import math
import os
import stat
from pathlib import Path
from typing import Any

from core.workflow import autopilot_config, scheduling_history, slot_sizing

PLUGIN_ID = "scheduling"


def _is_symlink_path(path: Path) -> bool:
    return path.is_symlink() or path.parent.is_symlink()


def _read_regular_text(path: Path) -> str | None:
    if _is_symlink_path(path) or not path.is_file():
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
    except OSError:
        os.close(fd)
        return None
    try:
        fh = os.fdopen(fd, "r", encoding="utf-8", errors="replace")
    except OSError:
        os.close(fd)
        return None
    with fh:
        try:
            return fh.read()
        except OSError:
            return None


def _read_slot_sizing_state_file(state_root: Path | str) -> dict[str, Any]:
    raw = _read_regular_text(slot_sizing.state_path(state_root))
    if raw is None:
        return {"levels": {}, "peaks": {}}
    try:
        data = json.loads(raw)
    except ValueError:
        return {"levels": {}, "peaks": {}}
    if not isinstance(data, dict):
        return {"levels": {}, "peaks": {}}
    levels = data.get("levels")
    peaks = data.get("peaks")
    return {
        "levels": copy.deepcopy(levels) if isinstance(levels, dict) else {},
        "peaks": copy.deepcopy(peaks) if isinstance(peaks, dict) else {},
    }


def _read_run_usage(
    state_root: Path | str,
    *,
    kind: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    raw = _read_regular_text(slot_sizing.usage_path(state_root))
    if raw is None:
        return []
    out: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        row_kind = item.get("kind")
        run_id = item.get("run_id")
        peak = item.get("peak_bytes")
        if not isinstance(row_kind, str) or not isinstance(run_id, str):
            continue
        if isinstance(peak, bool) or not isinstance(peak, (int, float)) or not math.isfinite(peak):
            continue
        if kind is not None and row_kind != kind:
            continue
        out.append({
            "kind": row_kind,
            "run_id": run_id,
            "peak_bytes": int(peak),
            "ended_at": item.get("ended_at"),
        })
    if limit is not None:
        if limit <= 0:
            return []
        if len(out) > limit:
            out = out[-limit:]
    return out


class SchedulingAdapter:
    """Thin read-only `scheduling` exclusive port provider."""

    plugin_id = PLUGIN_ID

    def load_history(
        self,
        state_root: Path | str,
        *,
        window_min: int | None = None,
        now: Any = None,
    ) -> list[dict[str, Any]]:
        return scheduling_history.load_records(state_root, window_min=window_min, now=now)

    def summarize_history(
        self,
        state_root: Path | str,
        *,
        window_min: int = scheduling_history.DEFAULT_WINDOW_MIN,
        now: Any = None,
        export_records: bool = False,
        limit: int | None = None,
    ) -> dict[str, Any]:
        return scheduling_history.summarize(
            state_root,
            window_min=window_min,
            now=now,
            export_records=export_records,
            limit=limit,
        )

    def load_run_usage(
        self,
        state_root: Path | str,
        *,
        kind: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        return _read_run_usage(state_root, kind=kind, limit=limit)

    def slot_sizing_state(
        self,
        state_root: Path | str,
        *,
        config: dict[str, Any] | None = None,
        readings: dict[str, Any] | None = None,
        quota_cap: int | None = None,
    ) -> dict[str, Any]:
        cfg = copy.deepcopy(config) if config is not None else self.active_config(state_root)
        kinds: dict[str, dict[str, Any]] = {}
        for kind in sorted(autopilot_config.DEFAULTS["slots"]):
            kinds[kind] = slot_sizing.explain(
                kind,
                state_root=state_root,
                config=cfg,
                readings=readings,
                quota_cap=quota_cap if kind == "background" else None,
            )
        return {
            "kinds": kinds,
            "state": _read_slot_sizing_state_file(state_root),
        }

    def active_config(self, state_root: Path | str) -> dict[str, Any]:
        return copy.deepcopy(autopilot_config.load(state_root))


PROVIDER = SchedulingAdapter()
