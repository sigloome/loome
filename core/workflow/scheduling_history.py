"""Autopilot scheduling history: private rolling JSONL log and read-only summary (standard library only).

Appends one compact structured record per autopilot tick to `<state-root>/workflow/scheduling-history.jsonl`
(mode `0600`, symlinks refused, rotated by retention days and record count) so admission thresholds,
auto slot-sizing layers, AIMD feedback transitions, queue demand and quota caps can be evaluated from
real history.

The timestamp fields (`timestamp` UTC ISO-8601 and `ts_ms` epoch milliseconds) and snapshot envelope
(`generated_at`, `window_minutes`) align with `telemetry.py` and system monitoring plugins for
downstream Workbench integration. No secrets, tokens or message bodies are stored (note that
`admission.reasons` may include local configuration or reader error text from the admission plugin).
"""

from __future__ import annotations

from collections import Counter
import datetime as dt
import fcntl
import json
import math
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import admission

HISTORY_NAME = "scheduling-history.jsonl"
SCHEMA_VERSION = 1
SOURCE_NAME = "autopilot_tick"
DEFAULT_RETENTION_DAYS = 30
DEFAULT_MAX_RECORDS = 10_000
DEFAULT_WINDOW_MIN = 1440  # 24 hours
MAX_WINDOW_MIN = 365 * 24 * 60
VALID_EVENTS = ("grow", "halve", "hold")


class SchedulingHistoryError(ValueError):
    """Invalid scheduling history query argument or state."""

    def __init__(self, message: str, code: str = "usage") -> None:
        super().__init__(message)
        self.code = code


def history_path(state_root: Path | str) -> Path:
    return Path(state_root) / "workflow" / HISTORY_NAME


def _is_symlink_path(path: Path) -> bool:
    return path.is_symlink() or path.parent.is_symlink()


def _utc_iso(ts_ms: int) -> str:
    return dt.datetime.fromtimestamp(ts_ms / 1000.0, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_epoch_ms(now: Any) -> int:
    return int(round(admission.epoch(now) * 1000.0))


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return int(value)
    return None


def _safe_float(value: Any, ndigits: int = 3) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return round(float(value), ndigits)
    return None


def _safe_pressure(value: Any) -> str | None:
    if value in ("normal", "warning", "critical"):
        return str(value)
    return None


def classify_event(level_before: int | None, level_after: int | None) -> str:
    """Classify an AIMD feedback transition as `grow`, `halve`, or `hold`."""
    if level_before is None or level_after is None:
        return "hold"
    if level_after > level_before:
        return "grow"
    if level_after < level_before:
        return "halve"
    return "hold"


def _percentile(values: list[float | int], pct: float) -> float | int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = int(math.ceil((pct / 100.0) * len(ordered))) - 1
    idx = max(0, min(len(ordered) - 1, idx))
    return ordered[idx]


def _numeric_stats(values: list[float | int]) -> dict[str, float | int] | None:
    if not values:
        return None
    return {
        "min": min(values),
        "p50": _percentile(values, 50),
        "p95": _percentile(values, 95),
        "max": max(values),
    }


def _compact_host(readings: dict[str, Any] | None) -> dict[str, Any]:
    r = readings if isinstance(readings, dict) else {}
    load_1m = _safe_float(r.get("load_1m"), 3)
    cpu_count = _safe_int(r.get("cpu_count"))
    if cpu_count is not None and cpu_count <= 0:
        cpu_count = None
    load_per_core = (
        round(load_1m / cpu_count, 3)
        if load_1m is not None and cpu_count is not None and cpu_count > 0
        else None
    )
    tp_label = r.get("thermal_pressure_label")
    return {
        "load_1m": load_1m,
        "cpu_count": cpu_count,
        "load_per_core": load_per_core,
        "cpu_pct": _safe_float(r.get("cpu_pct"), 2),
        "all_cpu_active_pct": _safe_float(r.get("all_cpu_active_pct"), 2),
        "p_core_pct": _safe_float(r.get("p_core_pct"), 2),
        "top_tier_active_pct": _safe_float(r.get("top_tier_active_pct"), 2),
        "e_core_pct": _safe_float(r.get("e_core_pct"), 2),
        "throttle_ratio": _safe_float(r.get("throttle_ratio"), 3),
        "thermal_pressure": _safe_int(r.get("thermal_pressure")),
        "thermal_pressure_label": str(tp_label) if isinstance(tp_label, str) and tp_label else None,
        "soc_temp_c": _safe_float(r.get("soc_temp_c"), 2),
        "package_watts": _safe_float(r.get("package_watts"), 2),
        "ram": _safe_int(r.get("ram")),
        "swap_used": _safe_int(r.get("swap_used")),
        "compressed": _safe_int(r.get("compressed")),
        "pressure": _safe_pressure(r.get("pressure")),
        "disk_free": _safe_int(r.get("disk_free")),
        "disk_total": _safe_int(r.get("disk_total")),
        "uptime_s": _safe_float(r.get("uptime_s"), 1),
    }


def _compact_layers(layers: Any) -> dict[str, int | None]:
    if not isinstance(layers, dict):
        return {}
    out: dict[str, int | None] = {}
    for key in ("max", "device", "feedback", "quota", "fixed"):
        if key in layers:
            out[key] = _safe_int(layers.get(key))
    return out


def _compact_slot_sizing(slot_sizing_info: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(slot_sizing_info, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for kind, info in sorted(slot_sizing_info.items()):
        if not isinstance(info, dict):
            continue
        mode = str(info.get("mode") or "fixed")
        level_before = _safe_int(info.get("level_before"))
        level_after = _safe_int(info.get("level_after"))
        event = info.get("event")
        if event not in VALID_EVENTS:
            event = classify_event(level_before, level_after)
        healthy = _safe_int(info.get("healthy"))
        if healthy is None and isinstance(info.get("feedback"), dict):
            healthy = _safe_int(info["feedback"].get("healthy"))
        out[str(kind)] = {
            "mode": mode,
            "effective": _safe_int(info.get("effective")),
            "bound": str(info.get("bound") or mode),
            "layers": _compact_layers(info.get("layers")),
            "healthy": healthy,
            "level_before": level_before,
            "level_after": level_after,
            "event": event,
            "running": _safe_int(info.get("running")) or 0,
            "waiting": _safe_int(info.get("waiting")) or 0,
        }
    return out


def build_record(
    *,
    now: Any = None,
    readings: dict[str, Any] | None = None,
    admission_enabled: bool = True,
    admit: bool = True,
    reasons: list[str] | None = None,
    early_pressure: list[str] | None = None,
    slot_sizing_info: dict[str, Any] | None = None,
    started: int = 0,
    skipped: int = 0,
    quota_cap: int | None = None,
    level: str | None = None,
    throttle_reasons: list[str] | None = None,
    throttle_severity: str | None = None,
) -> dict[str, Any]:
    """Build one compact, non-sensitive scheduling history record for an autopilot tick."""
    ts_ms = _to_epoch_ms(now)
    compact_slots = _compact_slot_sizing(slot_sizing_info)
    by_kind = {
        k: {"running": v["running"], "waiting": v["waiting"]}
        for k, v in compact_slots.items()
    }
    total_running = sum(v["running"] for v in by_kind.values())
    total_waiting = sum(v["waiting"] for v in by_kind.values())
    eff_level = level if level in ("ok", "throttled", "paused") else ("paused" if not admit else "ok")
    return {
        "schema": SCHEMA_VERSION,
        "timestamp": _utc_iso(ts_ms),
        "ts_ms": ts_ms,
        "source": SOURCE_NAME,
        "host": _compact_host(readings),
        "admission": {
            "enabled": bool(admission_enabled),
            "admit": bool(admit),
            "level": eff_level,
            **({"throttle_severity": throttle_severity} if throttle_severity in ("light", "heavy") else {}),
            "reasons": [str(x) for x in (reasons or [])],
            "throttle_reasons": [str(x) for x in (throttle_reasons or [])],
            "early_pressure": [str(x) for x in (early_pressure or [])],
        },
        "slot_sizing": compact_slots,
        "demand": {
            "running": total_running,
            "waiting": total_waiting,
            "started": max(0, _safe_int(started) or 0),
            "skipped": max(0, _safe_int(skipped) or 0),
            "by_kind": by_kind,
        },
        "quota_cap": _safe_int(quota_cap),
    }


@contextmanager
def _lock(target: Path):
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(f".{target.name}.lock")
    if lock_path.is_symlink():
        raise OSError(f"refusing to lock through a symlink: {lock_path}")
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _atomic_rewrite(target: Path, lines: list[str]) -> None:
    if _is_symlink_path(target):
        raise OSError(f"refusing to write through a symlink: {target}")
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".sched-hist-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _parse_line(raw: str) -> dict[str, Any] | None:
    try:
        item = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(item, dict):
        return None
    ts_ms = _safe_int(item.get("ts_ms"))
    if ts_ms is None:
        return None
    item["ts_ms"] = ts_ms
    return item


def _needs_rotation_bytes(raw_bytes: bytes, cutoff_ms: int, max_records: int) -> bool:
    if not raw_bytes:
        return False
    if not raw_bytes.endswith(b"\n"):
        return True
    lines = raw_bytes.splitlines()
    if len(lines) >= max_records:
        return True
    first = _parse_line(lines[0].decode("utf-8", errors="replace"))
    if first is None or first["ts_ms"] < cutoff_ms:
        return True
    return False


def append_record(
    state_root: Path | str,
    record: dict[str, Any],
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    max_records: int = DEFAULT_MAX_RECORDS,
    path: Path | None = None,
) -> Path:
    """Append one record atomically to the rolling `0600` JSONL log; refuses symlinks."""
    target = Path(path) if path is not None else history_path(state_root)
    if _is_symlink_path(target):
        raise OSError(f"refusing to write scheduling history through a symlink: {target}")
    eff_days = max(1, int(retention_days))
    eff_max = max(1, int(max_records))
    ts_ms = _safe_int(record.get("ts_ms"))
    if ts_ms is None:
        ts_ms = _to_epoch_ms(None)
        record = {**record, "ts_ms": ts_ms, "timestamp": _utc_iso(ts_ms)}
    cutoff_ms = ts_ms - eff_days * 86_400_000
    encoded = json.dumps(record, separators=(",", ":"), ensure_ascii=False)

    with _lock(target):
        if _is_symlink_path(target):
            raise OSError(f"refusing to write scheduling history through a symlink: {target}")
        try:
            raw_bytes = target.read_bytes()
        except FileNotFoundError:
            raw_bytes = None
        if raw_bytes is not None and _needs_rotation_bytes(raw_bytes, cutoff_ms, eff_max):
            kept_lines: list[str] = []
            for raw in raw_bytes.decode("utf-8", errors="replace").splitlines():
                parsed = _parse_line(raw)
                if parsed is not None and parsed["ts_ms"] >= cutoff_ms:
                    kept_lines.append(raw)
            kept_lines.append(encoded)
            if len(kept_lines) > eff_max:
                kept_lines = kept_lines[-eff_max:]
            _atomic_rewrite(target, kept_lines)
        else:
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(target), flags, 0o600)
            with os.fdopen(fd, "ab") as fh:
                fh.write((encoded + "\n").encode("utf-8"))
                fh.flush()
                try:
                    os.fchmod(fh.fileno(), 0o600)
                except OSError:
                    pass
    return target


def load_records(
    state_root: Path | str,
    *,
    window_min: int | None = None,
    now: Any = None,
    path: Path | None = None,
) -> list[dict[str, Any]]:
    """Read scheduling history records without writing. Skips symlinks and malformed lines."""
    target = Path(path) if path is not None else history_path(state_root)
    if _is_symlink_path(target) or not target.is_file():
        return []
    now_ms: int | None = None
    cutoff_ms: int | None = None
    if window_min is not None:
        now_ms = _to_epoch_ms(now)
        cutoff_ms = now_ms - int(window_min) * 60_000
    out: list[dict[str, Any]] = []
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw in lines:
        item = _parse_line(raw)
        if item is None:
            continue
        if cutoff_ms is not None and item["ts_ms"] < cutoff_ms:
            continue
        if now_ms is not None and item["ts_ms"] > now_ms:
            continue
        out.append(item)
    return out


def summarize(
    state_root: Path | str,
    *,
    window_min: int = DEFAULT_WINDOW_MIN,
    now: Any = None,
    path: Path | None = None,
    export_records: bool = False,
    limit: int | None = None,
) -> dict[str, Any]:
    """Read-only aggregation over scheduling history records within `window_min` minutes."""
    if isinstance(window_min, bool) or not isinstance(window_min, int) or window_min < 1 or window_min > MAX_WINDOW_MIN:
        raise SchedulingHistoryError(
            f"window_min must be an integer between 1 and {MAX_WINDOW_MIN}, got {window_min!r}",
            "usage",
        )
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        raise SchedulingHistoryError(f"limit must be a positive integer, got {limit!r}", "usage")

    now_ms = _to_epoch_ms(now)
    records = load_records(state_root, window_min=window_min, now=now_ms / 1000.0, path=path)

    total = len(records)
    admitted = 0
    paused = 0
    throttled = 0
    early_ticks = 0
    reason_counts: Counter[str] = Counter()
    early_counts: Counter[str] = Counter()

    load_per_core_vals: list[float] = []
    swap_vals: list[int] = []
    comp_vals: list[int] = []
    pressure_counts: Counter[str] = Counter()

    kind_data: dict[str, dict[str, Any]] = {}
    started_total = 0
    skipped_total = 0
    running_max = 0
    waiting_max = 0
    quota_caps: list[int] = []

    for rec in records:
        adm = rec.get("admission") if isinstance(rec.get("admission"), dict) else {}
        if adm.get("admit") is False:
            paused += 1
        else:
            admitted += 1
            if adm.get("level") == "throttled":
                throttled += 1
        for r in adm.get("reasons") or []:
            reason_counts[str(r)] += 1
        ep = adm.get("early_pressure") or []
        if ep:
            early_ticks += 1
            for s in ep:
                early_counts[str(s)] += 1

        host = rec.get("host") if isinstance(rec.get("host"), dict) else {}
        lpc = _safe_float(host.get("load_per_core"), 3)
        if lpc is not None:
            load_per_core_vals.append(lpc)
        sw = _safe_int(host.get("swap_used"))
        if sw is not None:
            swap_vals.append(sw)
        cp = _safe_int(host.get("compressed"))
        if cp is not None:
            comp_vals.append(cp)
        pr = _safe_pressure(host.get("pressure"))
        if pr is not None:
            pressure_counts[pr] += 1

        slots = rec.get("slot_sizing") if isinstance(rec.get("slot_sizing"), dict) else {}
        for kind, sinfo in slots.items():
            if not isinstance(sinfo, dict):
                continue
            bucket = kind_data.setdefault(str(kind), {
                "samples": 0,
                "mode_counts": Counter(),
                "effective_vals": [],
                "effective_dist": Counter(),
                "bound_counts": Counter(),
                "events": Counter({"grow": 0, "halve": 0, "hold": 0}),
            })
            bucket["samples"] += 1
            bucket["mode_counts"][str(sinfo.get("mode") or "fixed")] += 1
            eff = _safe_int(sinfo.get("effective"))
            if eff is not None:
                bucket["effective_vals"].append(eff)
                bucket["effective_dist"][str(eff)] += 1
            bucket["bound_counts"][str(sinfo.get("bound") or "fixed")] += 1
            ev = sinfo.get("event")
            bucket["events"][ev if ev in VALID_EVENTS else "hold"] += 1

        demand = rec.get("demand") if isinstance(rec.get("demand"), dict) else {}
        started_total += max(0, _safe_int(demand.get("started")) or 0)
        skipped_total += max(0, _safe_int(demand.get("skipped")) or 0)
        running_max = max(running_max, _safe_int(demand.get("running")) or 0)
        waiting_max = max(waiting_max, _safe_int(demand.get("waiting")) or 0)

        qc = _safe_int(rec.get("quota_cap"))
        if qc is not None:
            quota_caps.append(qc)

    slot_summary: dict[str, dict[str, Any]] = {}
    for kind, b in sorted(kind_data.items()):
        slot_summary[kind] = {
            "samples": b["samples"],
            "mode_counts": dict(sorted(b["mode_counts"].items())),
            "effective": _numeric_stats(b["effective_vals"]),
            "effective_dist": dict(sorted(b["effective_dist"].items(), key=lambda kv: int(kv[0]))),
            "bound_counts": dict(b["bound_counts"].most_common()),
            "events": {ev: int(b["events"].get(ev, 0)) for ev in VALID_EVENTS},
        }

    result: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "generated_at": _utc_iso(now_ms),
        "window_minutes": int(window_min),
        "total_ticks": total,
        "time_range": {
            "first": _utc_iso(min(r["ts_ms"] for r in records)) if records else None,
            "last": _utc_iso(max(r["ts_ms"] for r in records)) if records else None,
        },
        "admission": {
            "admitted": admitted,
            "paused": paused,
            "throttled": throttled,
            "pause_rate": round(paused / total, 4) if total > 0 else 0.0,
            "early_pressure_ticks": early_ticks,
            "reasons": dict(reason_counts.most_common()),
            "early_pressure_signs": dict(early_counts.most_common()),
        },
        "host": {
            "load_per_core": _numeric_stats(load_per_core_vals),
            "swap_used_bytes": _numeric_stats(swap_vals),
            "compressed_bytes": _numeric_stats(comp_vals),
            "pressure_counts": dict(sorted(pressure_counts.items())),
        },
        "slot_sizing": slot_summary,
        "demand": {
            "started_total": started_total,
            "skipped_total": skipped_total,
            "running_max": running_max,
            "waiting_max": waiting_max,
        },
        "quota_cap": {
            "seen": len(quota_caps),
            "min": min(quota_caps) if quota_caps else None,
            "max": max(quota_caps) if quota_caps else None,
        },
    }
    if export_records:
        result["records"] = records[-limit:] if limit is not None else records
    return result
