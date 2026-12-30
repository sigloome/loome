"""Admission: pause or throttle new starts while the machine is under pressure (standard library only).

A reader (a plugin under `adapters/*/admission/reader.py`) supplies raw readings:

    read() -> {"disk_free": bytes, "disk_total": bytes, "compressed": bytes,
               "ram": bytes, "swap_used": bytes,
               "pressure": "normal" | "warning" | "critical" | None,
               "load_1m": float | None, "cpu_count": int | None,
               "uptime_s": float | None,
               "cpu_ticks": [user, system, idle, nice] | None,
               "cpu_pct": float | None,
               "all_cpu_active_pct": float | None,
               "top_tier_active_pct": float | None,
               "p_core_pct": float | None, "e_core_pct": float | None,
               "throttle_ratio": float | None,
               "p_core_count": int | None, "e_core_count": int | None,
               "thermal_level": int | None,
               "thermal_pressure": int | None,
               "thermal_pressure_label": str | None,
               "soc_temp_c": float | None, "package_watts": float | None}

A reader may take an optional `state_root` keyword so the disk reading follows the
state root's volume, an optional `top_processes(limit=5)` method to attribute pauses
or throttles to the busiest processes, and an optional `sample_short_cpu_pct()` method
to recover from a stale tick baseline. Core only applies thresholds; it never reads
system state itself.

Safety gate (`level="paused"`, `admit=False`) is fail closed for crash-protection
signals: disk free, compressed memory (when enabled), swap ceiling/growth, memory
pressure, boot cooldown, thermal pressure >= `thermal_pause_level` (with hysteresis
resuming at <= `thermal_resume_level`; unreadable `thermal_pressure` keeps an active
thermal pause latched), opt-in load-average thresholds (disabled by default since
D-47d31506), and unreadable required signals or reader/config errors. Pure active CPU% and thermal pressure at `thermal_throttle_level` never hard-pause
admission (D-e9f65958); they apply two-tier elastic throttling (`level="throttled"`,
`admit=True`): light throttle (`throttle_severity="light"`, `max_background_slots` capped
to `cpu_step_down_slots`, default 2) on elevated all-core CPU (`all_cpu_active_pct` /
`cpu_pct` >= `cpu_step_down_pct`) or compressed memory >= `compressed_throttle_pct_of_ram`
with `pressure == "warning"`; heavy throttle (`throttle_severity="heavy"`,
`max_background_slots=1`) on `thermal_pressure >= thermal_throttle_level` or latched CPU
hysteresis (and an unreadable CPU% while CPU throttle hysteresis is active stays heavily
throttled). All-core CPU signals (`all_cpu_active_pct`, `cpu_pct`) are preferred over
single-tier `top_tier_active_pct` / `p_core_pct` (D-b316daef), which remain in readings
for observability and fallback only. Only a disabled threshold (set to null in config, or
0 for boot_cooldown_sec) skips a signal. A run that is already running is never stopped by
this module.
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
STATE_NAME = "admission-state.json"
READER_ENV = "LOOME_ADMISSION_READER"
_PRESSURE_RANK = {"normal": 0, "warning": 1, "critical": 2}
_THERMAL_PRESSURE_LABELS = {0: "nominal", 1: "moderate", 2: "heavy", 3: "trapping", 4: "sleeping"}
_PROCESS_CLASSES = {"loome_self_apply", "loome_run", "loome_test", "external"}
LOOME_ROOT = Path(__file__).resolve().parents[2]


class AdmissionError(RuntimeError):
    """The admission reader could not be chosen or loaded."""


@dataclass
class Decision:
    admit: bool
    reasons: list[str] = field(default_factory=list)
    readings: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)  # non-pausing remarks (e.g. samples not saved)
    max_background_slots: int | None = None  # stepped concurrency cap when CPU/thermal is elevated
    level: str = "ok"  # "ok" | "throttled" | "paused"
    throttle_severity: str | None = None  # None | "light" | "heavy"
    safety_reasons: list[str] = field(default_factory=list)
    throttle_reasons: list[str] = field(default_factory=list)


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


def _state_path(state_root: Path) -> Path:
    return Path(state_root) / "workflow" / STATE_NAME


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


def _load_state(path: Path, notes: list[str]) -> tuple[dict[str, Any], bool]:
    """Load admission hysteresis state; returns `(state, symlinked)`."""
    empty: dict[str, Any] = {
        "cpu_consecutive": 0,
        "cpu_paused": False,
        "cpu_last_ticks": None,
        "cpu_last_t": None,
        "thermal_paused": False,
    }
    if path.is_symlink() or path.parent.is_symlink():
        notes.append(f"admission state file is a symlink, ignored: {path}")
        return empty, True
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty, False
    if not isinstance(raw, dict):
        return empty, False
    consec = raw.get("cpu_consecutive")
    if isinstance(consec, bool) or not isinstance(consec, int) or consec < 0:
        consec = 0
    paused = bool(raw.get("cpu_paused")) if isinstance(raw.get("cpu_paused"), bool) else False
    thermal_paused = bool(raw.get("thermal_paused")) if isinstance(raw.get("thermal_paused"), bool) else False
    ticks = raw.get("cpu_last_ticks")
    if not _valid_ticks(ticks):
        ticks = None
    last_t = raw.get("cpu_last_t")
    if isinstance(last_t, bool) or not isinstance(last_t, (int, float)) or not math.isfinite(float(last_t)):
        last_t = None
    return {
        "cpu_consecutive": consec,
        "cpu_paused": paused,
        "cpu_last_ticks": [int(v) for v in ticks] if ticks is not None else None,
        "cpu_last_t": float(last_t) if last_t is not None else None,
        "thermal_paused": thermal_paused,
    }, False


def _write_state(path: Path, state: dict[str, Any]) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise OSError(f"refusing to write through a symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".adm-state-")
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


def _valid_ticks(value: Any) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) == 4
        and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in value)
    )


def _cpu_pct_from_ticks(prev: list[int] | tuple[int, ...] | None, curr: list[int] | tuple[int, ...]) -> float | None:
    if not prev or not _valid_ticks(prev) or not _valid_ticks(curr):
        return None
    deltas = [int(c) - int(p) for p, c in zip(prev, curr)]
    if any(d < 0 for d in deltas):
        return None
    total = sum(deltas)
    if total <= 0:
        return None
    busy = deltas[0] + deltas[1] + deltas[3]
    return round(max(0.0, min(100.0, 100.0 * busy / total)), 2)


def _sanitize_proc_name(raw: Any) -> str:
    text = str(raw or "").split("?", 1)[0].strip()
    text = text.replace("\\", "/").rsplit("/", 1)[-1]
    text = "".join(ch for ch in text if 32 <= ord(ch) < 127).strip()
    return (text or "unknown")[:48]


def _sanitize_top_processes(raw: Any, limit: int = 5) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw[:limit]:
        if not isinstance(item, dict):
            continue
        cls = item.get("class")
        if cls not in _PROCESS_CLASSES:
            cls = "external"
        try:
            raw_pid = item["pid"]
            raw_ppid = item.get("ppid", 0)
            raw_cpu = item.get("cpu_pct", 0.0)
            raw_rss = item.get("rss_mib", 0.0)
            if (
                isinstance(raw_pid, bool)
                or isinstance(raw_ppid, bool)
                or isinstance(raw_cpu, bool)
                or isinstance(raw_rss, bool)
            ):
                continue
            pid = int(raw_pid)
            ppid = int(raw_ppid)
            cpu_f = float(raw_cpu)
            rss_f = float(raw_rss)
            if not math.isfinite(cpu_f) or not math.isfinite(rss_f):
                continue
            cpu_pct = round(max(0.0, cpu_f), 1)
            rss_mib = round(max(0.0, rss_f), 1)
        except (KeyError, TypeError, ValueError):
            continue
        out.append({
            "pid": pid,
            "ppid": ppid,
            "cpu_pct": cpu_pct,
            "rss_mib": rss_mib,
            "name": _sanitize_proc_name(item.get("name")),
            "class": cls,
        })
    return out


def _attach_top_processes(reader: Any, out_readings: dict[str, Any], limit: int = 5) -> None:
    fn = getattr(reader, "top_processes", None)
    if not callable(fn):
        return
    try:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        raw = fn(limit=limit) if "limit" in params else fn()
    except Exception:  # noqa: BLE001 - attribution never breaks admission
        return
    sanitized = _sanitize_top_processes(raw, limit=limit)
    if sanitized:
        out_readings["top_processes"] = sanitized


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


def _pct(value: Any, name: str) -> float:
    out = _num(value, name)
    if out < 0 or out > 100:
        raise ValueError(f"{name} must be in [0, 100], got {value!r}")
    return out


def _pick_cpu_signal(readings: dict[str, Any]) -> tuple[str | None, float | None]:
    """Select the primary active CPU% signal, preferring all-core utilization over single-tier residency."""
    for key, label in (
        ("all_cpu_active_pct", "CPU"),
        ("cpu_pct", "CPU"),
        ("top_tier_active_pct", "P-core CPU"),
        ("p_core_pct", "P-core CPU"),
    ):
        raw = readings.get(key)
        if raw is not None:
            return label, _pct(raw, key)
    return None, None


def _thermal_label(level: int, readings: dict[str, Any]) -> str:
    raw = readings.get("thermal_pressure_label")
    if isinstance(raw, str) and raw:
        return raw
    return _THERMAL_PRESSURE_LABELS.get(level, f"level {level}")


def _evaluate(
    cfg: dict[str, Any], readings: dict[str, Any], state_root: Path, t_now: float,
    record: bool, notes: list[str], out_readings: dict[str, Any] | None = None,
    reader: Any = None,
) -> tuple[list[str], list[str], int | None, str | None]:
    """Apply thresholds; returns `(safety_reasons, throttle_reasons, max_background_slots, throttle_severity)`."""
    reasons: list[str] = []
    throttle_reasons: list[str] = []
    max_background_slots: int | None = None
    throttle_severity: str | None = None
    target_readings = out_readings if out_readings is not None else readings

    def _apply_throttle(cap: int, severity: str) -> None:
        nonlocal max_background_slots, throttle_severity
        max_background_slots = cap if max_background_slots is None else min(max_background_slots, cap)
        if throttle_severity != "heavy":
            throttle_severity = severity

    raw_step_down_slots = cfg.get("cpu_step_down_slots", 2)
    if raw_step_down_slots is None:
        step_down_slots = 2
    else:
        if isinstance(raw_step_down_slots, bool) or not isinstance(raw_step_down_slots, int) or raw_step_down_slots < 1:
            raise ValueError(f"cpu_step_down_slots must be an integer >= 1 or null, got {raw_step_down_slots!r}")
        step_down_slots = raw_step_down_slots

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

    # Real CPU% (elastic throttle, never a hard safety pause per D-e9f65958) and thermal pressure.
    state_p = _state_path(state_root)
    state_loaded = False
    state: dict[str, Any] = {}
    state_symlinked = False
    state_dirty = False

    def _ensure_state() -> dict[str, Any]:
        nonlocal state_loaded, state, state_symlinked
        if not state_loaded:
            state, state_symlinked = _load_state(state_p, notes)
            state_loaded = True
        return state

    tp_pause_cfg = cfg.get("thermal_pause_level")
    tp_resume_cfg = cfg.get("thermal_resume_level")
    tp_throttle_cfg = cfg.get("thermal_throttle_level")
    if tp_pause_cfg is not None:
        if isinstance(tp_pause_cfg, bool) or not isinstance(tp_pause_cfg, int) or tp_pause_cfg < 0:
            raise ValueError(f"thermal_pause_level must be a non-negative integer or null, got {tp_pause_cfg!r}")
    if tp_resume_cfg is not None:
        if isinstance(tp_resume_cfg, bool) or not isinstance(tp_resume_cfg, int) or tp_resume_cfg < 0:
            raise ValueError(f"thermal_resume_level must be a non-negative integer or null, got {tp_resume_cfg!r}")
        if tp_pause_cfg is not None and tp_resume_cfg > tp_pause_cfg:
            raise ValueError(
                f"thermal_resume_level ({tp_resume_cfg}) must be <= thermal_pause_level ({tp_pause_cfg})"
            )
    if tp_throttle_cfg is not None:
        if isinstance(tp_throttle_cfg, bool) or not isinstance(tp_throttle_cfg, int) or tp_throttle_cfg < 0:
            raise ValueError(f"thermal_throttle_level must be a non-negative integer or null, got {tp_throttle_cfg!r}")

    tp_raw = readings.get("thermal_pressure")
    if tp_raw is not None:
        if isinstance(tp_raw, bool) or not isinstance(tp_raw, int) or tp_raw < 0:
            raise TypeError(f"thermal_pressure must be a non-negative integer, got {tp_raw!r}")
        st = _ensure_state()
        tp_label = _thermal_label(tp_raw, readings)
        if tp_pause_cfg is not None:
            was_tp_paused = bool(st.get("thermal_paused", False))
            if tp_raw >= tp_pause_cfg:
                if not was_tp_paused:
                    st["thermal_paused"] = True
                    state_dirty = True
                reasons.append(
                    f"thermal pressure is {tp_label} (level {tp_raw} >= pause level {tp_pause_cfg})"
                )
            elif was_tp_paused:
                if tp_resume_cfg is None or tp_raw <= tp_resume_cfg:
                    st["thermal_paused"] = False
                    state_dirty = True
                else:
                    reasons.append(
                        f"thermal pressure is {tp_label} (level {tp_raw}, resume at <= {tp_resume_cfg})"
                    )
        elif st.get("thermal_paused"):
            st["thermal_paused"] = False
            state_dirty = True
        if not st.get("thermal_paused") and tp_throttle_cfg is not None and tp_raw >= tp_throttle_cfg:
            throttle_reasons.append(
                f"thermal pressure is {tp_label} (level {tp_raw} >= throttle level {tp_throttle_cfg})"
            )
            _apply_throttle(1, "heavy")
    elif "thermal_pressure" in readings:
        st = _ensure_state()
        if tp_pause_cfg is None:
            if st.get("thermal_paused"):
                st["thermal_paused"] = False
                state_dirty = True
        elif st.get("thermal_paused"):
            reasons.append("thermal pressure unreadable while thermal pause hysteresis is active")

    cpu_pause = cfg.get("cpu_pause_pct")
    cpu_signal_valid = False
    if cpu_pause is not None:
        # Validate all CPU config thresholds unconditionally when CPU gating is active.
        pause_pct = _pct(cpu_pause, "cpu_pause_pct")
        resume_cfg = cfg.get("cpu_resume_pct")
        resume_pct = pause_pct if resume_cfg is None else _pct(resume_cfg, "cpu_resume_pct")
        if resume_pct > pause_pct:
            raise ValueError(f"cpu_resume_pct ({resume_pct}) must be <= cpu_pause_pct ({pause_pct})")
        consec_req_cfg = cfg.get("cpu_consecutive_samples", 2)
        if isinstance(consec_req_cfg, bool) or not isinstance(consec_req_cfg, int) or consec_req_cfg < 1:
            raise ValueError(f"cpu_consecutive_samples must be an integer >= 1, got {consec_req_cfg!r}")
        step_down_cfg = cfg.get("cpu_step_down_pct")
        step_down_pct = _pct(step_down_cfg, "cpu_step_down_pct") if step_down_cfg is not None else None
        stale_sec_cfg = cfg.get("cpu_stale_sec", 120)
        stale_sec = _num(stale_sec_cfg, "cpu_stale_sec") if stale_sec_cfg is not None else None
        if stale_sec is not None and stale_sec < 0:
            raise ValueError(f"cpu_stale_sec must be >= 0, got {stale_sec_cfg!r}")

        has_cpu_keys = any(
            k in readings for k in ("top_tier_active_pct", "p_core_pct", "all_cpu_active_pct", "cpu_pct", "cpu_ticks")
        )
        if has_cpu_keys:
            state = _ensure_state()

        cpu_pct_val: float | None = None
        warming_up_ticks = False
        stale_ticks = False
        if "cpu_ticks" in readings and readings.get("cpu_ticks") is not None:
            curr_ticks = readings.get("cpu_ticks")
            if not _valid_ticks(curr_ticks):
                raise TypeError(f"cpu_ticks must be 4 non-negative ints, got {curr_ticks!r}")
            curr_list = [int(v) for v in curr_ticks]
            prev_ticks = state.get("cpu_last_ticks")
            prev_t = state.get("cpu_last_t")
            if prev_ticks is not None and prev_t is not None and stale_sec is not None and (t_now - prev_t) > stale_sec:
                # Baseline is stale (e.g. after a long blocked tick or sleep); never average over 30m.
                stale_ticks = True
                notes.append(f"cpu tick baseline stale ({t_now - prev_t:.0f}s > {stale_sec:.0f}s); using fresh reading")
            elif prev_ticks is not None and (prev_t is None or t_now >= prev_t):
                delta_pct = _cpu_pct_from_ticks(prev_ticks, curr_list)
                if delta_pct is not None:
                    cpu_pct_val = delta_pct
                    target_readings["cpu_pct"] = delta_pct
            elif prev_ticks is None:
                warming_up_ticks = True
            state["cpu_last_ticks"] = curr_list
            state["cpu_last_t"] = t_now
            state_dirty = True

        # Prefer all-core CPU utilization (`all_cpu_active_pct`, fresh short sample on stale
        # ticks, fresh tick delta, `cpu_pct`) over single-tier residency (`top_tier_active_pct`,
        # `p_core_pct`), which stays in readings for observability and fallback only (D-b316daef).
        signal_label: str | None = None
        signal_pct: float | None = None
        raw_all_cpu = readings.get("all_cpu_active_pct")
        if raw_all_cpu is not None:
            signal_label, signal_pct = "CPU", _pct(raw_all_cpu, "all_cpu_active_pct")
        if signal_pct is None:
            if stale_ticks and reader is not None and callable(getattr(reader, "sample_short_cpu_pct", None)):
                try:
                    short_pct = reader.sample_short_cpu_pct()
                except Exception as exc:
                    short_pct = None
                    notes.append(f"short CPU sample failed: {exc}")
                if short_pct is not None:
                    signal_label, signal_pct = "CPU", _pct(short_pct, "cpu_pct")
                    target_readings["cpu_pct"] = signal_pct
            if signal_pct is None and cpu_pct_val is not None:
                signal_label, signal_pct = "CPU", cpu_pct_val
            elif signal_pct is None and readings.get("cpu_pct") is not None:
                signal_label, signal_pct = "CPU", _pct(readings.get("cpu_pct"), "cpu_pct")
        if signal_pct is None:
            for key, label in (
                ("top_tier_active_pct", "P-core CPU"),
                ("p_core_pct", "P-core CPU"),
            ):
                raw_sig = readings.get(key)
                if raw_sig is not None:
                    signal_label = label
                    signal_pct = _pct(raw_sig, key)
                    break

        cpu_signal_valid = signal_pct is not None

        if has_cpu_keys and signal_pct is not None:
            was_paused = bool(state.get("cpu_paused", False))
            consec = int(state.get("cpu_consecutive", 0))
            if was_paused:
                if signal_pct <= resume_pct:
                    new_paused, new_consec = False, 0
                else:
                    new_paused, new_consec = True, max(consec, consec_req_cfg)
                    throttle_reasons.append(
                        f"{signal_label} {signal_pct:.1f}% is above resume threshold {resume_pct:.1f}% "
                        f"(CPU throttle hysteresis)"
                    )
                    _apply_throttle(1, "heavy")
            else:
                if signal_pct >= pause_pct:
                    new_consec = consec + 1
                    if new_consec >= consec_req_cfg:
                        new_paused = True
                        throttle_reasons.append(
                            f"{signal_label} {signal_pct:.1f}% is at or above {pause_pct:.1f}% "
                            f"({new_consec}/{consec_req_cfg} consecutive samples)"
                        )
                        _apply_throttle(1, "heavy")
                    else:
                        new_paused = False
                        notes.append(
                            f"{signal_label} {signal_pct:.1f}% at or above {pause_pct:.1f}% "
                            f"({new_consec}/{consec_req_cfg} consecutive)"
                        )
                else:
                    new_paused, new_consec = False, 0

            if new_paused != was_paused or new_consec != consec:
                state["cpu_paused"] = new_paused
                state["cpu_consecutive"] = new_consec
                state_dirty = True

            if not new_paused and step_down_pct is not None and signal_pct >= step_down_pct:
                _apply_throttle(step_down_slots, "light")
                throttle_reasons.append(
                    f"{signal_label} {signal_pct:.1f}% is at or above step-down threshold {step_down_pct:.1f}%"
                )
        elif has_cpu_keys and signal_pct is None:
            if state.get("cpu_paused"):
                throttle_reasons.append("CPU utilization unreadable while CPU throttle hysteresis is active")
                _apply_throttle(1, "heavy")
            elif (
                not warming_up_ticks
                and not stale_ticks
                and not (cfg.get("load_max_per_core") is not None and "load_1m" in readings)
            ):
                reasons.append("CPU utilization unreadable")

    if record and state_loaded and state_dirty and not state_symlinked:
        try:
            _write_state(state_p, state)
        except OSError as exc:
            notes.append(f"admission state not saved: {exc}")

    # 1-minute load average per CPU core (off by default per D-47d31506; opt in via config).
    # Uses `load_extreme_per_core` when CPU% gating is active and valid; otherwise
    # uses `load_max_per_core` for older readers, disabled CPU%, or unreadable CPU%.
    if cpu_pause is not None and cpu_signal_valid:
        load_key = "load_extreme_per_core"
        load_max = cfg.get("load_extreme_per_core")
    else:
        load_key = "load_max_per_core"
        load_max = cfg.get("load_max_per_core")
    if load_max is not None:
        max_per_core = _num(load_max, load_key)
        if max_per_core < 0:
            raise ValueError(f"{load_key} must be >= 0, got {load_max!r}")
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

    # Soft guard: high compressed memory paired with warning memory pressure applies light throttle.
    comp_thr_pct = cfg.get("compressed_throttle_pct_of_ram")
    if comp_thr_pct is not None:
        comp_thr_num = _pct(comp_thr_pct, "compressed_throttle_pct_of_ram")
        if readings.get("pressure") == "warning":
            compressed, ram = readings.get("compressed"), readings.get("ram")
            if compressed is not None and ram:
                comp_thr_limit = comp_thr_num / 100 * _num(ram, "ram")
                if _num(compressed, "compressed") >= comp_thr_limit:
                    throttle_reasons.append(
                        f"compressed memory {_fmt_gib(compressed)} is at or above {_fmt_gib(comp_thr_limit)} "
                        f"({comp_thr_pct}% of {_fmt_gib(ram)} RAM) with warning memory pressure"
                    )
                    _apply_throttle(step_down_slots, "light")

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
    if reasons:
        return reasons, throttle_reasons, None, None
    return reasons, throttle_reasons, max_background_slots, throttle_severity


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
            return Decision(True, [], {}, ["admission disabled"], level="ok")
        t_now = _epoch(now)
    except Exception as exc:
        msg = f"config unavailable: {exc}"
        return Decision(False, [msg], {}, level="paused", safety_reasons=[msg])
    try:
        if reader is None:
            reader = load_reader()
        readings = _call_read(reader, state_root)
    except Exception as exc:  # fail closed: any reader problem pauses admission
        msg = f"reader unavailable: {exc}"
        return Decision(False, [msg], {}, level="paused", safety_reasons=[msg])

    notes: list[str] = []
    out_readings = dict(readings)
    try:
        safety_reasons, throttle_reasons, max_background_slots, throttle_severity = _evaluate(
            cfg, readings, state_root, t_now, record, notes, out_readings=out_readings, reader=reader,
        )
    except Exception as exc:  # bad reading types or config values
        _attach_top_processes(reader, out_readings)
        msg = f"admission check failed: {exc}"
        return Decision(False, [msg], out_readings, notes, level="paused", safety_reasons=[msg])
    if safety_reasons or throttle_reasons:
        _attach_top_processes(reader, out_readings)
    level = "paused" if safety_reasons else ("throttled" if throttle_reasons else "ok")
    return Decision(
        not safety_reasons,
        safety_reasons,
        out_readings,
        notes,
        max_background_slots=max_background_slots,
        level=level,
        throttle_severity=None if safety_reasons else throttle_severity,
        safety_reasons=safety_reasons,
        throttle_reasons=throttle_reasons,
    )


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
    """Signs that the machine is heading towards a pause or heavy throttle, before admission denies.

    Pressure "critical" (when `pause_on_pressure` is active); compressed memory at 75% of the
    admission threshold (when configured); swap used at 75% of `swap_used_max_gib` (when
    configured); swap growth at 50% of the admission swap threshold (over the same sample
    window); thermal pressure at or above `thermal_throttle_level` (when configured and valid);
    or latched CPU throttle hysteresis (`cpu_paused` in admission state when `cpu_pause_pct` is
    active). Single-tick light CPU step-down does not emit an early-pressure sign (D-b316daef).
    `cfg` is the `admission` config section. Reads the samples and state files, never writes them.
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
        tp_throttle_cfg = cfg.get("thermal_throttle_level")
        tp_raw = readings.get("thermal_pressure")
        if (
            not isinstance(tp_throttle_cfg, bool)
            and isinstance(tp_throttle_cfg, int)
            and tp_throttle_cfg >= 0
            and not isinstance(tp_raw, bool)
            and isinstance(tp_raw, int)
            and tp_raw >= 0
            and tp_raw >= tp_throttle_cfg
        ):
            signs.append(f"thermal pressure is {_thermal_label(tp_raw, readings)} (level {tp_raw})")
        if cfg.get("cpu_pause_pct") is not None:
            if cfg.get("enabled", True) is not False:
                st, _symlinked = _load_state(_state_path(Path(state_root)), [])
                if st.get("cpu_paused"):
                    signs.append("CPU throttle hysteresis is active")
    except (TypeError, ValueError):
        pass
    return signs
