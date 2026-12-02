"""Admission: pause new starts while the machine is under pressure (standard library only).

A reader (a plugin under `adapters/*/admission/reader.py`) supplies raw readings:

    read() -> {"disk_free": bytes, "disk_total": bytes, "compressed": bytes,
               "ram": bytes, "swap_used": bytes,
               "pressure": "normal" | "warning" | "critical" | None}

Any key may be None when unknown. A reader may take an optional `state_root`
keyword so the disk reading follows the state root's volume. Core only applies
thresholds; it never reads system state itself. Fail closed: an unusable reader
pauses admission. A run that is already running is never stopped by this module.
"""

from __future__ import annotations

import importlib.util
import json
import inspect
import os
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import autopilot_config

GIB = 1024 ** 3
SAMPLES_NAME = "admission-samples.jsonl"
READER_ENV = "LOOME_ADMISSION_READER"
_PRESSURE_RANK = {"normal": 0, "warning": 1, "critical": 2}
LOOME_ROOT = Path(__file__).resolve().parents[2]


class AdmissionError(RuntimeError):
    """The admission reader could not be chosen or loaded."""


@dataclass
class Decision:
    admit: bool
    reasons: list[str] = field(default_factory=list)
    readings: dict[str, Any] = field(default_factory=dict)


def installed_readers(adapters_root: Path | None = None) -> list[Path]:
    root = Path(adapters_root) if adapters_root else LOOME_ROOT / "adapters"
    return sorted(root.glob("*/admission/reader.py"))


def load_reader(adapters_root: Path | None = None):
    """Load the reader module by path: $LOOME_ADMISSION_READER, else the only installed one."""
    env = os.environ.get(READER_ENV)
    if env:
        path = Path(env).expanduser()
        if not path.is_file():
            raise AdmissionError(f"{READER_ENV} points to a missing file: {path}")
    else:
        found = installed_readers(adapters_root)
        if len(found) != 1:
            names = ", ".join(str(p) for p in found) or "(none installed)"
            raise AdmissionError(f"expected exactly one admission reader, found: {names}; set {READER_ENV}")
        path = found[0]
    spec = importlib.util.spec_from_file_location(f"loome_admission_reader_{abs(hash(str(path)))}", path)
    if spec is None or spec.loader is None:
        raise AdmissionError(f"cannot load admission reader {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if not callable(getattr(mod, "read", None)):
        raise AdmissionError(f"admission reader {path} has no read()")
    return mod


def _call_read(reader: Any, state_root: Path) -> dict[str, Any]:
    fn = reader if callable(reader) and not hasattr(reader, "read") else reader.read
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        params = {}
    result = fn(state_root=state_root) if "state_root" in params else fn()
    if not isinstance(result, dict):
        raise AdmissionError("reader returned a non-dict reading")
    return result


def _samples_path(state_root: Path) -> Path:
    return Path(state_root) / "workflow" / SAMPLES_NAME


def _load_samples(path: Path, since: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            item = json.loads(line)
            t, used = float(item["t"]), int(item["swap_used"])
        except (ValueError, KeyError, TypeError):
            continue
        if t >= since:
            out.append({"t": t, "swap_used": used})
    return out


def _write_samples(path: Path, samples: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".samples-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for item in samples:
                fh.write(json.dumps(item) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _fmt_gib(value: float) -> str:
    return f"{value / GIB:.1f} GiB"


def _epoch(now: Any) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        return now.timestamp()
    return float(now)


def check(
    kind: str,
    *,
    state_root: Path | str,
    config: dict[str, Any] | None = None,
    reader: Any = None,
    record: bool = True,
    now: Any = None,
) -> Decision:
    """Decide whether a new run of `kind` may start.

    `kind` is accepted for per-kind rules later; phase 1 applies the same signals to
    all kinds. With record=False nothing is written (status views use this).
    """
    state_root = Path(state_root)
    cfg = (config if config is not None else autopilot_config.load(state_root))["admission"]
    t_now = _epoch(now)

    try:
        if reader is None:
            reader = load_reader()
        readings = _call_read(reader, state_root)
    except Exception as exc:  # fail closed: any reader problem pauses admission
        return Decision(False, [f"reader unavailable: {exc}"], {})

    reasons: list[str] = []
    free, total = readings.get("disk_free"), readings.get("disk_total")
    if free is not None:
        floor = float(cfg["disk_free_min_gib"]) * GIB
        label = f"{cfg['disk_free_min_gib']} GiB"
        if total is not None:
            pct_floor = float(cfg["disk_free_min_pct"]) / 100 * total
            if pct_floor > floor:
                floor, label = pct_floor, f"{cfg['disk_free_min_pct']}% of {_fmt_gib(total)}"
        if free < floor:
            reasons.append(f"disk free {_fmt_gib(free)} is below {_fmt_gib(floor)} (minimum {label})")

    compressed, ram = readings.get("compressed"), readings.get("ram")
    if compressed is not None and ram:
        limit = float(cfg["compressed_max_pct_of_ram"]) / 100 * ram
        if compressed >= limit:
            reasons.append(
                f"compressed memory {_fmt_gib(compressed)} is at or above {_fmt_gib(limit)} "
                f"({cfg['compressed_max_pct_of_ram']}% of {_fmt_gib(ram)} RAM)"
            )

    swap = readings.get("swap_used")
    if swap is not None:
        window = float(cfg["swap_window_min"]) * 60
        path = _samples_path(state_root)
        samples = _load_samples(path, t_now - window)
        if samples:
            oldest = min(samples, key=lambda s: s["t"])
            growth = swap - oldest["swap_used"]
            if growth >= float(cfg["swap_growth_gib"]) * GIB:
                minutes = (t_now - oldest["t"]) / 60
                reasons.append(
                    f"swap grew {_fmt_gib(growth)} in {minutes:.0f} min "
                    f"(limit {cfg['swap_growth_gib']} GiB per {cfg['swap_window_min']} min)"
                )
        if record:
            samples.append({"t": t_now, "swap_used": int(swap)})
            _write_samples(path, samples)

    level = cfg.get("pause_on_pressure")
    pressure = readings.get("pressure")
    if level in _PRESSURE_RANK and pressure in _PRESSURE_RANK:
        if _PRESSURE_RANK[pressure] >= _PRESSURE_RANK[level]:
            reasons.append(f"memory pressure is {pressure} (pause at {level})")

    return Decision(not reasons, reasons, dict(readings))
