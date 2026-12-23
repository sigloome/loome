"""Admission: pause new starts while the machine is under pressure (standard library only).

A reader (a plugin under `adapters/*/admission/reader.py`) supplies raw readings:

    read() -> {"disk_free": bytes, "disk_total": bytes, "compressed": bytes,
               "ram": bytes, "swap_used": bytes,
               "pressure": "normal" | "warning" | "critical" | None,
               "load_1m": float | None, "cpu_count": int | None,
               "uptime_s": float | None}

A reader may take an optional `state_root` keyword so the disk reading follows the
state root's volume. Core only applies thresholds; it never reads system state itself.

Fail closed: a reading that is None for an enabled signal is itself a pause reason, and
so is an unusable reader, a bad reading type or a bad config value (optional load/uptime
keys omitted by older custom readers are skipped when absent, and fail closed if present
as None). Only a disabled threshold (set to null in config, or 0 for boot_cooldown_sec)
skips a signal. A run that is already running is never stopped by this module.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import math
import os
import sys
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
    notes: list[str] = field(default_factory=list)  # non-pausing remarks (e.g. samples not saved)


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
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # loading a plugin must not leave bytecode in its tree
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = previous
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


def _load_samples(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            item = json.loads(line)
            out.append({"t": float(item["t"]), "swap_used": int(item["swap_used"])})
        except (ValueError, KeyError, TypeError):
            continue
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


def epoch(now: Any) -> float:
    """Seconds since the epoch for a datetime, a number or None (now)."""
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        return now.timestamp()
    return float(now)


_epoch = epoch


def swap_window_samples(samples: list[dict[str, Any]], t_now: float, window_s: float) -> list[dict[str, Any]]:
    """Baseline candidates for swap growth: the newest sample older than the window (so sparse ticks
    still have a reference) plus every sample inside it."""
    cutoff = t_now - window_s
    inside = [s for s in samples if cutoff <= s["t"] <= t_now]
    before = [s for s in samples if s["t"] < cutoff]
    return ([max(before, key=lambda s: s["t"])] if before else []) + inside


def _num(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number, got {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def _evaluate(
    cfg: dict[str, Any], readings: dict[str, Any], state_root: Path, t_now: float,
    record: bool, notes: list[str],
) -> list[str]:
    """Apply thresholds; returns pause reasons. May raise on bad types (caller fails closed)."""
    reasons: list[str] = []

    # Disk: floor is the larger of the GiB minimum and the percentage of the volume.
    gib_min, pct_min = cfg.get("disk_free_min_gib"), cfg.get("disk_free_min_pct")
    if gib_min is not None or pct_min is not None:
        free = readings.get("disk_free")
        total = readings.get("disk_total")
        if free is None:
            reasons.append("disk free unreadable")
        elif pct_min is not None and total is None:
            reasons.append("disk total unreadable")
        else:
            floor, label = 0.0, ""
            if gib_min is not None:
                floor, label = _num(gib_min, "disk_free_min_gib") * GIB, f"{gib_min} GiB"
            if pct_min is not None:
                pct_floor = _num(pct_min, "disk_free_min_pct") / 100 * _num(total, "disk_total")
                if pct_floor > floor:
                    floor, label = pct_floor, f"{pct_min}% of {_fmt_gib(total)}"
            if _num(free, "disk_free") < floor:
                reasons.append(f"disk free {_fmt_gib(free)} is below {_fmt_gib(floor)} (minimum {label})")

    # Compressed memory.
    comp_pct = cfg.get("compressed_max_pct_of_ram")
    if comp_pct is not None:
        compressed, ram = readings.get("compressed"), readings.get("ram")
        if compressed is None:
            reasons.append("compressed memory unreadable")
        elif not ram:
            reasons.append("RAM size unreadable")
        else:
            limit = _num(comp_pct, "compressed_max_pct_of_ram") / 100 * _num(ram, "ram")
            if _num(compressed, "compressed") >= limit:
                reasons.append(
                    f"compressed memory {_fmt_gib(compressed)} is at or above {_fmt_gib(limit)} "
                    f"({comp_pct}% of {_fmt_gib(ram)} RAM)"
                )

    # Swap usage ceiling and swap growth over a window.
    growth_gib = cfg.get("swap_growth_gib")
    max_swap_gib = cfg.get("swap_used_max_gib")
    max_swap_limit = None
    if max_swap_gib is not None:
        max_swap_num = _num(max_swap_gib, "swap_used_max_gib")
        if max_swap_num < 0:
            raise ValueError(f"swap_used_max_gib must be >= 0, got {max_swap_gib!r}")
        max_swap_limit = max_swap_num * GIB
    if growth_gib is not None or max_swap_limit is not None:
        swap = readings.get("swap_used")
        if swap is None:
            reasons.append("swap usage unreadable")
        else:
            swap = int(_num(swap, "swap_used"))
            if max_swap_limit is not None and swap >= max_swap_limit:
                reasons.append(
                    f"swap used {_fmt_gib(swap)} is at or above {_fmt_gib(max_swap_limit)} "
                    f"(limit {max_swap_gib} GiB)"
                )
            if growth_gib is not None:
                window = _num(cfg.get("swap_window_min"), "swap_window_min") * 60
                limit = _num(growth_gib, "swap_growth_gib") * GIB
                path = _samples_path(state_root)
                if path.is_symlink():
                    notes.append(f"samples file is a symlink, ignored: {path}")
                    samples = []
                else:
                    samples = _load_samples(path)
                kept = swap_window_samples(samples, t_now, window)
                if kept:
                    base = min(kept, key=lambda s: s["swap_used"])
                    growth = swap - base["swap_used"]
                    if growth >= limit:
                        minutes = (t_now - base["t"]) / 60
                        reasons.append(
                            f"swap grew {_fmt_gib(growth)} in {minutes:.0f} min "
                            f"(limit {growth_gib} GiB per {cfg['swap_window_min']} min)"
                        )
                if record and not path.is_symlink():
                    try:
                        _write_samples(path, [*kept, {"t": t_now, "swap_used": swap}])
                    except OSError as exc:
                        notes.append(f"swap samples not saved: {exc}")

    # 1-minute load average per CPU core (optional keys when omitted by older custom readers).
    load_max = cfg.get("load_max_per_core")
    if load_max is not None:
        max_per_core = _num(load_max, "load_max_per_core")
        if max_per_core < 0:
            raise ValueError(f"load_max_per_core must be >= 0, got {load_max!r}")
        if "load_1m" in readings or "cpu_count" in readings:
            load_1m = readings.get("load_1m")
            cpu_count = readings.get("cpu_count")
            if load_1m is None:
                reasons.append("load average unreadable")
            elif cpu_count is None:
                reasons.append("CPU count unreadable")
            else:
                load_val = _num(load_1m, "load_1m")
                if load_val < 0:
                    raise ValueError(f"load_1m must be >= 0, got {load_1m!r}")
                if isinstance(cpu_count, bool) or not isinstance(cpu_count, int):
                    raise TypeError(f"cpu_count must be an integer, got {cpu_count!r}")
                if cpu_count <= 0:
                    reasons.append("CPU count unreadable")
                else:
                    limit = max_per_core * cpu_count
                    if load_val >= limit:
                        reasons.append(
                            f"1m load average {load_val:.2f} is at or above {limit:.2f} "
                            f"({load_max} per core across {cpu_count} cores)"
                        )

    # Post-boot cooldown (optional key when omitted by older custom readers).
    cooldown = cfg.get("boot_cooldown_sec")
    if cooldown is not None:
        cooldown_s = _num(cooldown, "boot_cooldown_sec")
        if cooldown_s < 0:
            raise ValueError(f"boot_cooldown_sec must be >= 0, got {cooldown!r}")
        if cooldown_s > 0 and "uptime_s" in readings:
            uptime_s = readings.get("uptime_s")
            if uptime_s is None:
                reasons.append("uptime unreadable")
            else:
                up = _num(uptime_s, "uptime_s")
                if up < 0:
                    raise ValueError(f"uptime_s must be >= 0, got {uptime_s!r}")
                if up < cooldown_s:
                    reasons.append(f"system uptime {up:.0f}s is below boot cooldown {cooldown_s:.0f}s")

    # Memory pressure level.
    level = cfg.get("pause_on_pressure")
    if level is not None and level != "off":
        if level not in _PRESSURE_RANK:
            reasons.append(f"invalid pause_on_pressure {level!r} (expected normal, warning, critical or null)")
        else:
            pressure = readings.get("pressure")
            if pressure is None:
                reasons.append("memory pressure unreadable")
            elif pressure not in _PRESSURE_RANK:
                reasons.append(f"memory pressure reading {pressure!r} not recognised")
            elif _PRESSURE_RANK[pressure] >= _PRESSURE_RANK[level]:
                reasons.append(f"memory pressure is {pressure} (pause at {level})")
    return reasons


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
    all kinds. With record=False nothing is written (status views use this). Any
    failure while reading or evaluating pauses with a reason; this never raises.
    """
    state_root = Path(state_root)
    readings: dict[str, Any] = {}
    try:
        cfg = (config if config is not None else autopilot_config.load(state_root))["admission"]
        if not isinstance(cfg, dict):
            raise TypeError(f"admission config must be an object, got {type(cfg).__name__}")
        if "enabled" in cfg and not isinstance(cfg["enabled"], bool):
            raise TypeError(f"admission.enabled must be bool, got {type(cfg['enabled']).__name__}")
        if cfg.get("enabled") is False:
            return Decision(True, [], {}, ["admission disabled"])
        t_now = _epoch(now)
    except Exception as exc:
        return Decision(False, [f"config unavailable: {exc}"], {})
    try:
        if reader is None:
            reader = load_reader()
        readings = _call_read(reader, state_root)
    except Exception as exc:  # fail closed: any reader problem pauses admission
        return Decision(False, [f"reader unavailable: {exc}"], {})

    notes: list[str] = []
    try:
        reasons = _evaluate(cfg, readings, state_root, t_now, record, notes)
    except Exception as exc:  # bad reading types or config values
        return Decision(False, [f"admission check failed: {exc}"], dict(readings), notes)
    return Decision(not reasons, reasons, dict(readings), notes)


def read_readings(state_root: Path | str, reader: Any = None) -> dict[str, Any]:
    """Raw readings from the reader, for callers that need them without a decision (never raises).

    An unusable reader gives `{}`: callers then see no readings, the same as an unreadable signal.
    """
    try:
        return _call_read(load_reader() if reader is None else reader, Path(state_root))
    except Exception:  # noqa: BLE001 - same contract as `check`: reader problems do not propagate
        return {}


def early_pressure(
    cfg: dict[str, Any], readings: dict[str, Any], state_root: Path | str, now: Any = None,
) -> list[str]:
    """Signs that the machine is heading towards a pause, before admission would deny.

    Pressure "critical" (when `pause_on_pressure` is active); compressed memory at 75% of the
    admission threshold (when configured); swap used at 75% of `swap_used_max_gib` (when
    configured); swap growth at 50% of the admission swap threshold (over the same sample
    window). `cfg` is the `admission` config section. Reads the samples file, never writes it.
    A disabled threshold, a missing reading or a bad value contributes no sign (admission itself
    fails closed on those).
    """
    signs: list[str] = []
    try:
        pressure = readings.get("pressure")
        if cfg.get("pause_on_pressure") not in (None, "off") and pressure == "critical":
            signs.append(f"memory pressure is {pressure}")
        comp_pct, compressed, ram = cfg.get("compressed_max_pct_of_ram"), readings.get("compressed"), readings.get("ram")
        if comp_pct is not None and compressed is not None and ram:
            if _num(compressed, "compressed") >= 0.75 * _num(comp_pct, "compressed_max_pct_of_ram") / 100 * _num(ram, "ram"):
                signs.append(f"compressed memory {_fmt_gib(compressed)} is at 75% of its limit")
        growth_gib, swap = cfg.get("swap_growth_gib"), readings.get("swap_used")
        max_swap_gib = cfg.get("swap_used_max_gib")
        if max_swap_gib is not None and swap is not None:
            max_swap_num = _num(max_swap_gib, "swap_used_max_gib")
            if max_swap_num >= 0 and _num(swap, "swap_used") >= 0.75 * max_swap_num * GIB:
                signs.append(f"swap used {_fmt_gib(swap)} is at 75% of its limit")
        if growth_gib is not None and swap is not None:
            path = _samples_path(Path(state_root))
            samples = [] if path.is_symlink() else _load_samples(path)
            kept = swap_window_samples(samples, epoch(now),
                                       _num(cfg.get("swap_window_min"), "swap_window_min") * 60)
            if kept:
                growth = int(_num(swap, "swap_used")) - min(s["swap_used"] for s in kept)
                if growth >= 0.5 * _num(growth_gib, "swap_growth_gib") * GIB:
                    signs.append(f"swap grew {_fmt_gib(growth)}, at 50% of its limit")
    except (TypeError, ValueError):
        pass
    return signs
