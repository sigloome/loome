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
    "slots": {"background": 1, "chat": 2},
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
    "notify_policy": None,
}


class AutopilotConfigError(ValueError):
    """The config file exists but cannot be used."""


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
    if not path.is_file():
        return copy.deepcopy(DEFAULTS)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise AutopilotConfigError(f"cannot read autopilot config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise AutopilotConfigError(f"autopilot config {path} must be a JSON object")
    return _merge(DEFAULTS, data)
