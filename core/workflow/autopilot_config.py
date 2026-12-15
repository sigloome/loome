"""Machine-level autopilot config: <state-root>/config/autopilot.json (standard library only)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

# Note: `resume.max_attempts` bounds crash-resume only (interrupted runs). Quota waits,
# their attempt counts and jitter belong to `delivery.scheduling.auto_continue`.
DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "slots": {"background": 1, "chat": 2, "scheduled": 1},
    "admission": {
        "disk_free_min_gib": 30,
        "disk_free_min_pct": 10,
        "compressed_max_pct_of_ram": 40,
        "swap_growth_gib": 1,
        "swap_window_min": 15,
        "pause_on_pressure": "critical",
    },
    "resume": {"max_attempts": 3},
    "models": {},
    "ceiling": "T1",
    "gates": {},
    "outlets": ["local"],
    # Per-outlet settings, keyed by outlet name; each outlet sees only its own entry.
    "outlet_settings": {},
    "notify_policy": None,
}


class AutopilotConfigError(ValueError):
    """The config file exists but cannot be used."""


class AutopilotConfigSymlinkError(AutopilotConfigError):
    """The config path (or its directory) is a symlink; refused."""


_SECTION_TYPES = {
    "enabled": bool, "slots": dict, "admission": dict, "resume": dict, "models": dict,
    "ceiling": str, "gates": dict, "outlets": list, "outlet_settings": dict,
}


def config_path(state_root: Path | str) -> Path:
    return Path(state_root) / "config" / "autopilot.json"


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load(state_root: Path | str) -> dict[str, Any]:
    """Defaults deep-merged with the config file; a missing file gives the defaults."""
    path = config_path(state_root)
    if path.is_symlink() or path.parent.is_symlink():
        raise AutopilotConfigSymlinkError(f"autopilot config {path}: refusing to read through a symlink")
    if not path.is_file():
        return copy.deepcopy(DEFAULTS)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise AutopilotConfigError(f"cannot read autopilot config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise AutopilotConfigError(f"autopilot config {path} must be a JSON object")
    for key, want in _SECTION_TYPES.items():
        if key in data and not isinstance(data[key], want):
            raise AutopilotConfigError(
                f"autopilot config {path}: {key!r} must be {want.__name__}, got {type(data[key]).__name__}"
            )
    if "notify_policy" in data and data["notify_policy"] is not None and not isinstance(
            data["notify_policy"], (str, dict, list)):
        raise AutopilotConfigError(f"autopilot config {path}: 'notify_policy' has an unsupported type")
    return _merge(DEFAULTS, data)
