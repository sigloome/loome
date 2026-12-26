"""Queue starvation monitor (standard library only).

Detects sustained periods where auto-startable work is waiting, admission allows
starts, no background run is active, and no maintenance task is running. Emits a
deduplicated diagnostic event once sustained for at least `threshold_min`, with
cooldown suppression. Persists minimal state atomically (`0o600`), refusing symlinks.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from pathlib import Path
from typing import Any

from . import admission

_LOG = logging.getLogger(__name__)
STATE_NAME = "starvation-state.json"
DEFAULT_THRESHOLD_MIN = 30.0
DEFAULT_COOLDOWN_MIN = 60.0


def state_path(state_root: Path | str) -> Path:
    return Path(state_root) / "workflow" / STATE_NAME


def _valid_ts(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def _is_symlinked(path: Path) -> bool:
    return path.is_symlink() or path.parent.is_symlink()


def _load_state(path: Path) -> dict[str, float | None]:
    empty: dict[str, float | None] = {"since_t": None, "last_emitted_t": None}
    if _is_symlinked(path):
        return empty
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(raw, dict):
        return empty
    return {
        "since_t": _valid_ts(raw.get("since_t")),
        "last_emitted_t": _valid_ts(raw.get("last_emitted_t")),
    }


def _write_state(path: Path, state: dict[str, float | None]) -> None:
    if _is_symlinked(path):
        raise OSError(f"refusing to write through a symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".starvation-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(state, sort_keys=True) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def reset(state_root: Path | str) -> None:
    """Clear persisted starvation tracking state if safe."""
    path = state_path(state_root)
    if _is_symlinked(path):
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _optional_minutes(value: Any, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number or None, got {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if out < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return out


def check(
    state_root: Path | str,
    *,
    ready_auto_start: int,
    admit: bool,
    running: int,
    active_maintenance: int = 0,
    blocked_by_manual: int = 0,
    unstartable: int = 0,
    skipped_reasons: dict[str, int] | list[str] | None = None,
    threshold_min: float | None = DEFAULT_THRESHOLD_MIN,
    cooldown_min: float | None = DEFAULT_COOLDOWN_MIN,
    now: Any = None,
    record: bool = True,
) -> dict[str, Any] | None:
    """Evaluate queue starvation and return a diagnostic event when sustained."""
    threshold = _optional_minutes(threshold_min, "threshold_min")
    cooldown = _optional_minutes(cooldown_min, "cooldown_min")
    if threshold is None or threshold <= 0:
        return None
    path = state_path(state_root)
    if _is_symlinked(path):
        return None

    t_now = admission.epoch(now)
    state = _load_state(path)
    orig = dict(state)

    effective_startable = max(
        0, int(ready_auto_start) - max(0, int(blocked_by_manual)) - max(0, int(unstartable))
    )
    starved = (
        effective_startable > 0
        and admit is True
        and running == 0
        and active_maintenance == 0
    )
    if not starved:
        state["since_t"] = None
        if running > 0 or effective_startable <= 0:
            state["last_emitted_t"] = None
        if record and state != orig:
            try:
                _write_state(path, state)
            except OSError as exc:
                _LOG.warning("starvation state not saved: %s", exc)
        return None

    since_t = state["since_t"]
    if since_t is None or t_now < since_t:
        since_t = t_now
        state["since_t"] = since_t

    duration_min = (t_now - since_t) / 60.0
    event: dict[str, Any] | None = None
    if duration_min >= threshold:
        last_emitted = state["last_emitted_t"]
        cooldown_s = cooldown * 60.0 if (cooldown is not None and cooldown > 0) else 0.0
        in_cooldown = (
            cooldown_s > 0
            and last_emitted is not None
            and 0 <= (t_now - last_emitted) < cooldown_s
        )
        if not in_cooldown:
            state["last_emitted_t"] = t_now
            event = {
                "event": "queue_starvation",
                "at": t_now,
                "duration_min": round(duration_min, 2),
                "threshold_min": threshold,
                "ready_count": int(ready_auto_start),
                "startable_count": effective_startable,
                "blocked_by_manual": int(blocked_by_manual),
                "skipped_reasons": skipped_reasons if skipped_reasons is not None else {},
            }

    if record and state != orig:
        try:
            _write_state(path, state)
        except OSError as exc:
            _LOG.warning("starvation state not saved: %s", exc)
    return event
