"""Adaptive closed-loop scheduling tuner plugin (standard library only, zero LLM cost).

Implements the 5-method `ScheduledTaskPlugin` protocol (`core/workflow/scheduled_task.py`)
under the `scheduled_task` collect port, consuming the required `scheduling` exclusive port
and the optional `sysmon` exclusive port (`WI-02f44072` / `D-b316daef` / `D-3c54d6d4`).

When `sysmon` is absent, the tuner degrades gracefully to scheduling-history-only metrics and
records `degraded_no_sysmon: true` in findings, proposals, and `<state-root>/workflow/tuner-history.jsonl`.
All runtime adjustments target strictly bounded Tier-1 actuators written atomically (`0600`,
symlink-refused) to `<state-root>/workflow/tuner-overrides.json`, never overriding keys explicitly
pinned in user `<state-root>/config/autopilot.json` and never touching Tier-3 safety redlines.
"""

from __future__ import annotations

import copy
import datetime as dt
import fcntl
import json
import math
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from core.workflow import autopilot_config
from core.workflow.scheduled_task import (
    ApplyResult,
    DeferredTask,
    Proposal,
    ScanFinding,
    ScheduleSpec,
)

PLUGIN_ID = "scheduling-tuner"
DEFAULT_INTERVAL_S = 1800
DEFAULT_WINDOW_MIN = 120
DEFAULT_MIN_SAMPLES = 6
DEFAULT_CANARY_MIN = 60
DEFAULT_COOLDOWN_MIN = 120
DEFAULT_INTERFERER_RSS_GIB = 4.0
DEFAULT_INTERFERER_CPU_PCT = 100.0
DEFAULT_INTERFERER_MIN_SAMPLES = 3

HISTORY_NAME = "tuner-history.jsonl"
HISTORY_MAX_RECORDS = 500
GIB = 1024 ** 3

# Ordered single-step schedules for Tier-1 actuators.
_SCALE_UP_PLAN: tuple[tuple[str, int | float], ...] = (
    ("weight_budget", 1),
    ("self_apply.max_parallel", 1),
    ("slots.background.min", 1),
    ("admission.cpu_step_down_pct", 5.0),
)

_SCALE_DOWN_PLAN: tuple[tuple[str, int | float], ...] = (
    ("weight_budget", -1),
    ("self_apply.max_parallel", -1),
    ("slots.background.min", -1),
    ("admission.cpu_step_down_pct", -5.0),
    ("slots.background.max", -1),
    ("admission.cpu_pause_pct", -2.0),
)


# --- Context & time helpers -----------------------------------------------------


def _now_utc(ctx: Any) -> dt.datetime:
    extra = _extra(ctx)
    raw = extra.get("now") if "now" in extra else getattr(ctx, "now", None)
    if isinstance(raw, dt.datetime):
        return raw.astimezone(dt.timezone.utc) if raw.tzinfo else raw.replace(tzinfo=dt.timezone.utc)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
        return dt.datetime.fromtimestamp(float(raw), tz=dt.timezone.utc)
    return dt.datetime.now(dt.timezone.utc)


def _iso(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_epoch_ms(ts: dt.datetime) -> int:
    return int(round(ts.astimezone(dt.timezone.utc).timestamp() * 1000.0))


def _parse_iso(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def _extra(ctx: Any) -> dict[str, Any]:
    raw = getattr(ctx, "extra", None)
    return dict(raw) if isinstance(raw, dict) else {}


def _state_root(ctx: Any) -> Path | None:
    extra = _extra(ctx)
    sr = extra.get("state_root") or getattr(ctx, "state_root", None)
    return Path(sr) if sr else None


def _plugin_cfg(ctx: Any) -> dict[str, Any]:
    extra = _extra(ctx)
    all_cfgs = extra.get("plugin_configs")
    cfg = dict(all_cfgs[PLUGIN_ID]) if isinstance(all_cfgs, dict) and isinstance(all_cfgs.get(PLUGIN_ID), dict) else {}
    return {
        "interval_s": max(60, int(cfg.get("interval_s", DEFAULT_INTERVAL_S))),
        "window_min": max(15, int(cfg.get("window_min", DEFAULT_WINDOW_MIN))),
        "min_samples": max(2, int(cfg.get("min_samples", DEFAULT_MIN_SAMPLES))),
        "canary_min": max(5, int(cfg.get("canary_min", DEFAULT_CANARY_MIN))),
        "cooldown_min": max(10, int(cfg.get("cooldown_min", DEFAULT_COOLDOWN_MIN))),
        "interferer_rss_gib": float(cfg.get("interferer_rss_gib", DEFAULT_INTERFERER_RSS_GIB)),
        "interferer_cpu_pct": float(cfg.get("interferer_cpu_pct", DEFAULT_INTERFERER_CPU_PCT)),
        "interferer_min_samples": max(1, int(cfg.get("interferer_min_samples", DEFAULT_INTERFERER_MIN_SAMPLES))),
    }


def _resolve_port_provider(ctx: Any, port: str) -> Any | None:
    extra = _extra(ctx)
    direct = extra.get(f"{port}_provider")
    if direct is not None:
        return direct
    resolution = extra.get("resolution") or getattr(ctx, "resolution", None)
    if resolution is not None and callable(getattr(resolution, "provider", None)):
        prov = resolution.provider(port)
        if prov is not None:
            return prov
    providers = extra.get("providers") or getattr(ctx, "providers", None)
    if isinstance(providers, dict):
        items = providers.get(port) or []
        if isinstance(items, list) and len(items) == 1 and isinstance(items[0], tuple) and len(items[0]) == 2:
            return items[0][1]
    return None


# --- Private atomic persistence (0600, symlink-refused) -------------------------


def overrides_path(state_root: Path | str) -> Path:
    return autopilot_config.tuner_overrides_path(state_root)


def history_path(state_root: Path | str) -> Path:
    return Path(state_root) / "workflow" / HISTORY_NAME


def _reject_symlink(path: Path) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise PermissionError(f"refusing symlinked tuner state path: {path}")


@contextmanager
def _state_lock(state_root: Path):
    wf_dir = state_root / "workflow"
    if wf_dir.is_symlink():
        raise PermissionError(f"refusing symlinked workflow dir: {wf_dir}")
    wf_dir.mkdir(parents=True, exist_ok=True)
    lock_path = wf_dir / ".tuner-overrides.lock"
    if lock_path.is_symlink():
        raise PermissionError(f"refusing symlinked tuner lock: {lock_path}")
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _atomic_write_text(path: Path, text: str) -> None:
    _reject_symlink(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _default_state() -> dict[str, Any]:
    return {
        "schema": 1,
        "overrides": {},
        "previous_overrides": {},
        "applied_at": None,
        "applied_ts_ms": None,
        "cooldown_until": None,
        "canary_pending": False,
        "baseline_metrics": {},
        "last_action": None,
        "seq": 0,
    }


def load_tuner_state(state_root: Path | str) -> dict[str, Any]:
    """Read `<state-root>/workflow/tuner-overrides.json` (symlink-refused, default on missing/corrupt)."""
    path = overrides_path(state_root)
    if path.is_symlink() or path.parent.is_symlink():
        raise PermissionError(f"refusing symlinked tuner state path: {path}")
    if not path.is_file():
        return _default_state()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            raw = json.loads(fh.read())
    except (OSError, ValueError):
        return _default_state()
    if not isinstance(raw, dict):
        return _default_state()
    st = _default_state()
    st["overrides"] = autopilot_config.sanitize_tuner_overrides(raw.get("overrides"))
    st["previous_overrides"] = autopilot_config.sanitize_tuner_overrides(raw.get("previous_overrides"))
    applied_at_raw = raw.get("applied_at")
    st["applied_at"] = (
        applied_at_raw if isinstance(applied_at_raw, str) and _parse_iso(applied_at_raw) is not None else None
    )
    raw_ts_ms = raw.get("applied_ts_ms")
    st["applied_ts_ms"] = (
        int(raw_ts_ms)
        if isinstance(raw_ts_ms, int) and not isinstance(raw_ts_ms, bool) and raw_ts_ms >= 0
        else None
    )
    st["cooldown_until"] = raw.get("cooldown_until") if isinstance(raw.get("cooldown_until"), str) else None
    raw_canary = bool(raw.get("canary_pending")) if isinstance(raw.get("canary_pending"), bool) else False
    st["canary_pending"] = raw_canary and (st["applied_at"] is not None)
    st["baseline_metrics"] = dict(raw.get("baseline_metrics")) if isinstance(raw.get("baseline_metrics"), dict) else {}
    st["last_action"] = raw.get("last_action") if isinstance(raw.get("last_action"), str) else None
    seq = raw.get("seq")
    st["seq"] = int(seq) if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0 else 0
    return st


def _save_tuner_state_unlocked(state_root: Path, state: dict[str, Any]) -> None:
    raw_ts_ms = state.get("applied_ts_ms")
    clean = {
        "schema": 1,
        "overrides": autopilot_config.sanitize_tuner_overrides(state.get("overrides")),
        "previous_overrides": autopilot_config.sanitize_tuner_overrides(state.get("previous_overrides")),
        "applied_at": state.get("applied_at"),
        "applied_ts_ms": (
            int(raw_ts_ms)
            if isinstance(raw_ts_ms, int) and not isinstance(raw_ts_ms, bool) and raw_ts_ms >= 0
            else None
        ),
        "cooldown_until": state.get("cooldown_until"),
        "canary_pending": bool(state.get("canary_pending", False)),
        "baseline_metrics": dict(state.get("baseline_metrics") or {}),
        "last_action": state.get("last_action"),
        "seq": int(state.get("seq") or 0),
    }
    _atomic_write_text(overrides_path(state_root), json.dumps(clean, indent=2, sort_keys=True) + "\n")


def _append_history_unlocked(state_root: Path, event: dict[str, Any]) -> None:
    path = history_path(state_root)
    _reject_symlink(path)
    encoded = json.dumps(event, separators=(",", ":"), ensure_ascii=False)
    lines: list[str] = []
    if path.is_file():
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(path), flags)
            with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
                lines = [ln for ln in fh.read().splitlines() if ln.strip()]
        except OSError:
            lines = []
    lines.append(encoded)
    if len(lines) > HISTORY_MAX_RECORDS:
        lines = lines[-HISTORY_MAX_RECORDS:]
    _atomic_write_text(path, "\n".join(lines) + "\n")


def _history_generation_token(state_root: Path) -> str:
    """Derive a deterministic generation token from `<state-root>/workflow/tuner-history.jsonl`."""
    path = history_path(state_root)
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        return "0"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    count = 0
    last_at = ""
    try:
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                count += 1
                raw_ts = row.get("ts") if isinstance(row.get("ts"), str) else row.get("at")
                if isinstance(raw_ts, str) and raw_ts.strip():
                    last_at = "".join(ch for ch in raw_ts.strip() if ch.isalnum() or ch in ("-", "_"))
    except OSError:
        return "0"
    if count <= 0:
        return "0"
    return f"h{count}-{last_at}" if last_at else f"h{count}"


def _state_nonce(state_root: Path, state: dict[str, Any]) -> str:
    """Deterministic persisted-state nonce for Tier-1 fingerprints (never wall-clock `now`)."""
    raw_ts_ms = state.get("applied_ts_ms")
    if isinstance(raw_ts_ms, int) and not isinstance(raw_ts_ms, bool) and raw_ts_ms >= 0:
        return str(raw_ts_ms)
    applied_dt = _parse_iso(state.get("applied_at"))
    if applied_dt is not None:
        return str(_to_epoch_ms(applied_dt))
    return _history_generation_token(state_root)


# --- Metrics analysis -----------------------------------------------------------


def _p90(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(0.9 * len(ordered)) - 1))
    return round(float(ordered[idx]), 2)


def _is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _summarize_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    ticks = len(records)
    if ticks == 0:
        return {
            "ticks": 0,
            "waiting_share": 0.0,
            "throttled_share": 0.0,
            "busy_share": 0.0,
            "throttled_or_busy_share": 0.0,
            "paused_ticks": 0,
            "thermal_ge2_share": 0.0,
            "thermal_max": 0,
            "thermal_all_nominal": True,
            "all_cpu_p90": None,
            "compressed_pct_max": None,
            "mem_warning_share": 0.0,
            "swap_growth_gib": 0.0,
            "swap_stable": True,
            "skipped_total": 0,
            "quota_zero_share": 0.0,
        }

    waiting_ticks = 0
    throttled_ticks = 0
    busy_ticks = 0
    throttled_or_busy_ticks = 0
    paused_ticks = 0
    thermal_ge2_ticks = 0
    thermal_max = 0
    thermal_all_nominal = True
    cpu_vals: list[float] = []
    comp_pcts: list[float] = []
    mem_warning_ticks = 0
    swap_vals: list[int] = []
    skipped_total = 0
    quota_zero_ticks = 0

    for rec in records:
        adm = rec.get("admission") if isinstance(rec.get("admission"), dict) else {}
        host = rec.get("host") if isinstance(rec.get("host"), dict) else {}
        demand = rec.get("demand") if isinstance(rec.get("demand"), dict) else {}
        slots_info = rec.get("slot_sizing") if isinstance(rec.get("slot_sizing"), dict) else {}
        bg_info = slots_info.get("background") if isinstance(slots_info.get("background"), dict) else {}

        waiting = int(demand.get("waiting") or 0)
        running = int(demand.get("running") or 0)
        skipped = int(demand.get("skipped") or 0)
        skipped_total += max(0, skipped)
        if waiting > 0:
            waiting_ticks += 1

        is_paused = adm.get("admit") is False or adm.get("level") == "paused"
        if is_paused:
            paused_ticks += 1
        is_throttled = (not is_paused) and adm.get("level") == "throttled"
        if is_throttled:
            throttled_ticks += 1

        eff_bg = bg_info.get("effective")
        is_busy = running > 0 and (
            waiting > 0
            or skipped > 0
            or (isinstance(eff_bg, int) and not isinstance(eff_bg, bool) and eff_bg > 0 and running >= eff_bg)
        )
        if is_busy:
            busy_ticks += 1
        if is_throttled or is_busy:
            throttled_or_busy_ticks += 1

        tp = host.get("thermal_pressure")
        if isinstance(tp, int) and not isinstance(tp, bool):
            thermal_max = max(thermal_max, tp)
            if tp != 0:
                thermal_all_nominal = False
            if tp >= 2:
                thermal_ge2_ticks += 1

        cpu_val = host.get("all_cpu_active_pct")
        if not _is_num(cpu_val):
            cpu_val = host.get("cpu_pct")
        if _is_num(cpu_val):
            cpu_vals.append(float(cpu_val))

        ram = host.get("ram")
        comp = host.get("compressed")
        if _is_num(ram) and float(ram) > 0 and _is_num(comp):
            comp_pcts.append(round((float(comp) / float(ram)) * 100.0, 2))

        if host.get("pressure") in ("warning", "critical"):
            mem_warning_ticks += 1

        sw = host.get("swap_used")
        if _is_num(sw):
            swap_vals.append(int(sw))

        qc = rec.get("quota_cap")
        if isinstance(qc, int) and not isinstance(qc, bool) and qc <= 0:
            quota_zero_ticks += 1

    swap_growth_gib = 0.0
    if len(swap_vals) >= 2:
        # Track worst upward excursion from any earlier minimum in the window.
        min_seen = swap_vals[0]
        max_growth_bytes = 0
        for val in swap_vals[1:]:
            if val - min_seen > max_growth_bytes:
                max_growth_bytes = val - min_seen
            if val < min_seen:
                min_seen = val
        swap_growth_gib = round(max_growth_bytes / GIB, 3)

    return {
        "ticks": ticks,
        "waiting_share": round(waiting_ticks / ticks, 4),
        "throttled_share": round(throttled_ticks / ticks, 4),
        "busy_share": round(busy_ticks / ticks, 4),
        "throttled_or_busy_share": round(throttled_or_busy_ticks / ticks, 4),
        "paused_ticks": paused_ticks,
        "thermal_ge2_share": round(thermal_ge2_ticks / ticks, 4),
        "thermal_max": thermal_max,
        "thermal_all_nominal": thermal_all_nominal,
        "all_cpu_p90": _p90(cpu_vals),
        "compressed_pct_max": round(max(comp_pcts), 2) if comp_pcts else None,
        "mem_warning_share": round(mem_warning_ticks / ticks, 4),
        "swap_growth_gib": swap_growth_gib,
        "swap_stable": swap_growth_gib < 0.5,
        "skipped_total": skipped_total,
        "quota_zero_share": round(quota_zero_ticks / ticks, 4),
    }


def _analyze_sysmon_interferers(
    sysmon_samples: list[dict[str, Any]],
    *,
    rss_gib_limit: float,
    cpu_pct_limit: float,
    min_samples: int,
) -> tuple[bool, list[dict[str, Any]]]:
    """Return `(any_blocking_interferer, sustained_anomalies)` from sysmon rolling samples."""
    rss_bytes_limit = rss_gib_limit * GIB
    stats: dict[str, dict[str, Any]] = {}
    any_blocking = False

    for sample in sysmon_samples:
        attr = sample.get("attribution") if isinstance(sample.get("attribution"), dict) else {}
        ext = attr.get("external_interferers") if isinstance(attr.get("external_interferers"), dict) else {}
        items = ext.get("items") if isinstance(ext.get("items"), list) else []
        seen_in_sample: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            rss_b = float(item.get("rss_bytes") or 0.0) if _is_num(item.get("rss_bytes")) else 0.0
            cpu_p = float(item.get("cpu_pct") or 0.0) if _is_num(item.get("cpu_pct")) else 0.0
            if rss_b >= rss_bytes_limit or cpu_p >= cpu_pct_limit:
                any_blocking = True
                key = name.lower()
                bucket = stats.setdefault(key, {
                    "name": name,
                    "samples": 0,
                    "peak_rss_gib": 0.0,
                    "peak_cpu_pct": 0.0,
                })
                if key not in seen_in_sample:
                    bucket["samples"] += 1
                    seen_in_sample.add(key)
                bucket["peak_rss_gib"] = max(bucket["peak_rss_gib"], round(rss_b / GIB, 2))
                bucket["peak_cpu_pct"] = max(bucket["peak_cpu_pct"], round(cpu_p, 1))

    sustained = [
        info for info in sorted(stats.values(), key=lambda x: (-x["peak_rss_gib"], -x["peak_cpu_pct"], x["name"]))
        if info["samples"] >= min_samples
    ]
    return any_blocking, sustained


# --- Actuator value & step selection -------------------------------------------


def _bg_slot_cfg(active_cfg: dict[str, Any]) -> dict[str, Any] | int:
    bg = (active_cfg.get("slots") or {}).get("background")
    if isinstance(bg, dict):
        return bg
    if isinstance(bg, int) and not isinstance(bg, bool):
        return bg
    return 1


def _effective_bg_slot_limit(
    sr: Path,
    active_cfg: dict[str, Any],
    records: list[dict[str, Any]],
    sched: Any,
) -> int:
    """Resolve the current effective background slot limit from recent history or slot sizing."""
    for rec in reversed(records):
        slots_info = rec.get("slot_sizing") if isinstance(rec.get("slot_sizing"), dict) else {}
        bg_info = slots_info.get("background") if isinstance(slots_info.get("background"), dict) else {}
        eff = bg_info.get("effective")
        if isinstance(eff, int) and not isinstance(eff, bool) and eff > 0:
            return eff
    if sched is not None and callable(getattr(sched, "slot_sizing_state", None)):
        try:
            ss = sched.slot_sizing_state(sr, config=active_cfg)
            bg_kind = ((ss.get("kinds") or {}).get("background") or {}) if isinstance(ss, dict) else {}
            eff = bg_kind.get("effective")
            if isinstance(eff, int) and not isinstance(eff, bool) and eff > 0:
                return eff
        except Exception:  # noqa: BLE001 - degrade cleanly to config fallback
            pass
    bg = _bg_slot_cfg(active_cfg)
    if isinstance(bg, dict):
        raw_min = bg.get("min")
        return max(1, int(raw_min) if isinstance(raw_min, int) and not isinstance(raw_min, bool) else 1)
    return max(1, int(bg))


def _current_actuator_value(
    key: str,
    active_cfg: dict[str, Any],
    *,
    effective_bg_slots: int | None = None,
) -> int | float | None:
    if key == "weight_budget":
        wb = active_cfg.get("weight_budget")
        if isinstance(wb, int) and not isinstance(wb, bool):
            return wb
        # Mirror autopilot's default effective weight budget: max(effective_bg_slots, self_apply.max_parallel, 1).
        if effective_bg_slots is not None and effective_bg_slots > 0:
            bg_n = effective_bg_slots
        else:
            bg = _bg_slot_cfg(active_cfg)
            if isinstance(bg, dict):
                raw_min = bg.get("min")
                bg_n = int(raw_min) if isinstance(raw_min, int) and not isinstance(raw_min, bool) else 1
            else:
                bg_n = int(bg)
        sa_n = int((active_cfg.get("self_apply") or {}).get("max_parallel", 3))
        return max(bg_n, sa_n, 1)
    if key == "self_apply.max_parallel":
        return int((active_cfg.get("self_apply") or {}).get("max_parallel", 3))
    if key == "slots.background.min":
        bg = _bg_slot_cfg(active_cfg)
        if isinstance(bg, dict):
            raw_min = bg.get("min")
            return int(raw_min) if isinstance(raw_min, int) and not isinstance(raw_min, bool) else 1
        return int(bg)
    if key == "slots.background.max":
        bg = _bg_slot_cfg(active_cfg)
        if isinstance(bg, dict):
            raw_max = bg.get("max")
            return int(raw_max) if isinstance(raw_max, int) and not isinstance(raw_max, bool) else 2
        return max(2, int(bg))
    if key.startswith("admission."):
        sub = key.split(".", 1)[1]
        val = (active_cfg.get("admission") or {}).get(sub)
        if _is_num(val):
            return round(float(val), 2)
    return None


def _set_nested(d: dict[str, Any], dotted: str, value: Any) -> dict[str, Any]:
    out = copy.deepcopy(d)
    parts = dotted.split(".")
    cur = out
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value
    return out


def _pick_step(
    plan: tuple[tuple[str, int | float], ...],
    active_cfg: dict[str, Any],
    current_overrides: dict[str, Any],
    pinned: set[str],
    *,
    effective_bg_slots: int | None = None,
) -> tuple[str, int | float, int | float, dict[str, Any]] | None:
    """Pick the first unpinned Tier-1 actuator that can take one bounded step within its envelope."""
    for key, delta in plan:
        if key in pinned:
            continue
        env = autopilot_config.TUNER_TIER1_ENVELOPES.get(key)
        if env is None:
            continue
        cur = _current_actuator_value(
            key, active_cfg, effective_bg_slots=effective_bg_slots
        )
        if cur is None:
            continue
        if env["type"] == "int":
            target: int | float = max(int(env["min"]), min(int(env["max"]), int(cur) + int(delta)))
        else:
            target = round(max(float(env["min"]), min(float(env["max"]), float(cur) + float(delta))), 2)

        # Enforce cross-field constraints against effective active_cfg values.
        if key == "slots.background.min":
            eff_max = _current_actuator_value("slots.background.max", active_cfg)
            if "slots.background.max" in pinned and eff_max is not None and target > int(eff_max):
                continue
        elif key == "slots.background.max":
            eff_min = _current_actuator_value("slots.background.min", active_cfg)
            if eff_min is not None and target < int(eff_min):
                continue
        elif key == "admission.cpu_step_down_pct":
            eff_pause = _current_actuator_value("admission.cpu_pause_pct", active_cfg)
            if eff_pause is not None and float(target) > float(eff_pause):
                target = round(float(eff_pause), 2)
        elif key == "admission.cpu_pause_pct":
            eff_res = _current_actuator_value("admission.cpu_resume_pct", active_cfg)
            eff_sd = _current_actuator_value("admission.cpu_step_down_pct", active_cfg)
            floor_val = max(
                float(env["min"]),
                float(eff_res) if eff_res is not None else 0.0,
                float(eff_sd) if eff_sd is not None else 0.0,
            )
            if float(target) < floor_val:
                target = round(floor_val, 2)

        if (delta > 0 and target <= cur) or (delta < 0 and target >= cur):
            continue

        candidate = _set_nested(current_overrides, key, target)
        if key == "slots.background.min" and "slots.background.max" not in pinned:
            eff_max = _current_actuator_value("slots.background.max", active_cfg)
            if eff_max is None or int(eff_max) < int(target):
                candidate = _set_nested(candidate, "slots.background.max", max(int(target), 2))

        sanitized = autopilot_config.sanitize_tuner_overrides(candidate)
        return key, cur, target, sanitized
    return None


# --- Plugin implementation ------------------------------------------------------


class SchedulingTunerPlugin:
    """Closed-loop adaptive scheduling tuner (`scheduled_task` collect-port provider)."""

    plugin_id = PLUGIN_ID

    def schedule_spec(self, ctx: Any) -> ScheduleSpec:
        pcfg = _plugin_cfg(ctx)
        return ScheduleSpec(
            task_id=PLUGIN_ID,
            interval_s=int(pcfg["interval_s"]),
            stagger_offset_s=0,
            requires_runner=False,
            description="Adaptive closed-loop scheduling tuner adjusting bounded Tier-1 actuators",
        )

    def scan(self, ctx: Any) -> list[ScanFinding]:
        sr = _state_root(ctx)
        if sr is None:
            return []
        sched = _resolve_port_provider(ctx, "scheduling")
        if sched is None:
            return []
        sysmon = _resolve_port_provider(ctx, "sysmon")
        degraded_no_sysmon = sysmon is None

        now = _now_utc(ctx)
        pcfg = _plugin_cfg(ctx)
        state = load_tuner_state(sr)
        active_cfg = sched.active_config(sr)
        pinned = autopilot_config.user_pinned_keys(sr)
        seq = int(state.get("seq") or 0)

        window_min = int(pcfg["window_min"])
        min_samples = int(pcfg["min_samples"])
        canary_min = int(pcfg["canary_min"])
        cooldown_min = int(pcfg["cooldown_min"])

        records = sched.load_history(sr, window_min=window_min, now=now)
        metrics = _summarize_records(records)
        effective_bg_slots = _effective_bg_slot_limit(sr, active_cfg, records, sched)

        sysmon_samples: list[dict[str, Any]] = []
        if sysmon is not None:
            try:
                sysmon_samples = list(
                    sysmon.load_history(sr, max_age_s=window_min * 60, now_s=now.timestamp()) or ()
                )
            except Exception:  # noqa: BLE001 - degrade gracefully if sysmon read fails
                sysmon_samples = []
                degraded_no_sysmon = True

        interferer_blocking, sustained_interferers = _analyze_sysmon_interferers(
            sysmon_samples,
            rss_gib_limit=float(pcfg["interferer_rss_gib"]),
            cpu_pct_limit=float(pcfg["interferer_cpu_pct"]),
            min_samples=int(pcfg["interferer_min_samples"]),
        )

        findings: list[ScanFinding] = []
        state_nonce = _state_nonce(sr, state)
        cooldown_until = _parse_iso(state.get("cooldown_until"))
        max_cooldown_span = dt.timedelta(minutes=cooldown_min * 3)
        in_cooldown = (
            cooldown_until is not None
            and now < cooldown_until
            and (cooldown_until - now) <= max_cooldown_span
        )

        # 1. Canary evaluation & automatic rollback / kept confirmation
        if state.get("canary_pending"):
            applied_at = _parse_iso(state.get("applied_at"))
            if applied_at is not None:
                applied_ts_ms = state.get("applied_ts_ms")
                if isinstance(applied_ts_ms, int) and not isinstance(applied_ts_ms, bool):
                    cutoff_ms = applied_ts_ms
                    applied_dt = dt.datetime.fromtimestamp(applied_ts_ms / 1000.0, tz=dt.timezone.utc)
                else:
                    # Legacy second-precision applied_at without applied_ts_ms: exclude same-second ticks.
                    cutoff_ms = _to_epoch_ms(applied_at) + 999
                    applied_dt = applied_at
                raw_elapsed_min = (now - applied_dt).total_seconds() / 60.0
                backward_skew = raw_elapsed_min < -(canary_min * 2)
                elapsed_min = max(0.0, raw_elapsed_min)
                canary_window = max(window_min, int(math.ceil(elapsed_min)) + 5)
                canary_pool = (
                    records
                    if canary_window == window_min
                    else sched.load_history(sr, window_min=canary_window, now=now)
                )
                post_records = (
                    list(records)
                    if backward_skew
                    else [r for r in canary_pool if int(r.get("ts_ms") or 0) > cutoff_ms]
                )
                if post_records:
                    post_metrics = _summarize_records(post_records)
                    baseline = state.get("baseline_metrics") or {}
                    raw_base_warn = baseline.get("mem_warning_share")
                    base_mem_warn = float(raw_base_warn) if _is_num(raw_base_warn) else 0.0

                    acute_reasons: list[str] = []
                    if post_metrics["thermal_ge2_share"] > 0.10:
                        acute_reasons.append(f"thermal>=2 share {post_metrics['thermal_ge2_share']:.0%} > 10%")
                    if post_metrics["paused_ticks"] > 0:
                        acute_reasons.append(f"paused ticks {post_metrics['paused_ticks']} > 0")
                    if post_metrics["swap_growth_gib"] >= 1.0:
                        acute_reasons.append(f"swap growth {post_metrics['swap_growth_gib']:.2f} GiB >= 1 GiB")

                    window_reasons = list(acute_reasons)
                    if (post_metrics["mem_warning_share"] - base_mem_warn) > 0.25:
                        window_reasons.append(
                            f"memory warning share jumped +{post_metrics['mem_warning_share'] - base_mem_warn:.0%}"
                        )
                    if post_metrics["all_cpu_p90"] is not None and post_metrics["all_cpu_p90"] > 90.0:
                        window_reasons.append(f"all-core CPU p90 {post_metrics['all_cpu_p90']:.1f}% > 90%")

                    window_ready = (
                        backward_skew
                        or (elapsed_min >= canary_min and len(post_records) >= min_samples)
                        or elapsed_min >= (canary_min * 2)
                    )
                    degrade_reasons = acute_reasons if acute_reasons else (window_reasons if window_ready else [])

                    if degrade_reasons:
                        reason = "canary degraded: " + "; ".join(degrade_reasons)
                        findings.append(ScanFinding(
                            fingerprint=f"{PLUGIN_ID}:rollback:{seq + 1}:{state_nonce}",
                            plugin_id=PLUGIN_ID,
                            title="Rollback Tier-1 scheduling overrides after canary degradation",
                            summary=reason,
                            severity="high",
                            kind="canary_rollback",
                            evidence={
                                "action": "rollback",
                                "reason": reason,
                                "previous_overrides": copy.deepcopy(state.get("previous_overrides") or {}),
                                "current_overrides": copy.deepcopy(state.get("overrides") or {}),
                                "metrics": post_metrics,
                                "baseline_metrics": baseline,
                                "cooldown_min": cooldown_min * 2,
                                "degraded_no_sysmon": degraded_no_sysmon,
                            },
                            needs_agent=False,
                            auto_fixable=True,
                        ))
                    elif window_ready:
                        reason = (
                            f"canary healthy over {post_metrics['ticks']} tick(s) / "
                            f"{elapsed_min:.0f} min; keeping overrides"
                        )
                        findings.append(ScanFinding(
                            fingerprint=f"{PLUGIN_ID}:kept:{seq + 1}:{state_nonce}",
                            plugin_id=PLUGIN_ID,
                            title="Confirm healthy Tier-1 scheduling canary",
                            summary=reason,
                            severity="low",
                            kind="canary_kept",
                            evidence={
                                "action": "kept",
                                "reason": reason,
                                "current_overrides": copy.deepcopy(state.get("overrides") or {}),
                                "metrics": post_metrics,
                                "degraded_no_sysmon": degraded_no_sysmon,
                            },
                            needs_agent=False,
                            auto_fixable=True,
                        ))
        else:
            # 2. Scale Down under sustained pressure (acute thermal overrides cooldown)
            has_enough = metrics["ticks"] >= min_samples
            acute_thermal = has_enough and metrics["thermal_ge2_share"] >= 0.15
            sustained_cpu = has_enough and metrics["all_cpu_p90"] is not None and metrics["all_cpu_p90"] >= 90.0
            sustained_mem = (
                has_enough
                and metrics["mem_warning_share"] >= 0.40
                and metrics["compressed_pct_max"] is not None
                and metrics["compressed_pct_max"] >= 55.0
            )
            pressure_reasons: list[str] = []
            if acute_thermal:
                pressure_reasons.append(f"thermal>=2 share {metrics['thermal_ge2_share']:.0%} >= 15%")
            if sustained_cpu:
                pressure_reasons.append(f"all-core CPU p90 {metrics['all_cpu_p90']:.1f}% >= 90%")
            if sustained_mem:
                pressure_reasons.append(
                    f"memory warning share {metrics['mem_warning_share']:.0%} with compressed "
                    f"{metrics['compressed_pct_max']:.1f}% >= 55% RAM"
                )

            if pressure_reasons and (not in_cooldown or acute_thermal):
                step = _pick_step(
                    _SCALE_DOWN_PLAN,
                    active_cfg,
                    state.get("overrides") or {},
                    pinned,
                    effective_bg_slots=effective_bg_slots,
                )
                if step is not None:
                    actuator, before_val, after_val, new_overrides = step
                    reason = "sustained pressure: " + "; ".join(pressure_reasons)
                    findings.append(ScanFinding(
                        fingerprint=f"{PLUGIN_ID}:scale_down:{actuator}:{before_val}->{after_val}:{seq + 1}:{state_nonce}",
                        plugin_id=PLUGIN_ID,
                        title=f"Scale down {actuator} ({before_val} -> {after_val})",
                        summary=reason,
                        severity="medium",
                        kind="scale_down",
                        evidence={
                            "action": "scale_down",
                            "actuator": actuator,
                            "before": before_val,
                            "after": after_val,
                            "new_overrides": new_overrides,
                            "metrics": metrics,
                            "cooldown_min": cooldown_min,
                            "degraded_no_sysmon": degraded_no_sysmon,
                            "reason": reason,
                        },
                        needs_agent=False,
                        auto_fixable=True,
                    ))
            elif has_enough and not in_cooldown and not pressure_reasons:
                # 3. Scale Up under sustained queue demand + throttling/busy + clear host headroom
                has_demand = metrics["waiting_share"] >= 0.30
                has_saturation = metrics["throttled_or_busy_share"] >= 0.40
                clear_headroom = (
                    metrics["thermal_all_nominal"]
                    and metrics["paused_ticks"] == 0
                    and metrics["swap_stable"]
                    and (metrics["all_cpu_p90"] is None or metrics["all_cpu_p90"] < 80.0)
                    and (metrics["compressed_pct_max"] is None or metrics["compressed_pct_max"] < 50.0)
                    and not interferer_blocking
                )
                if has_demand and has_saturation and clear_headroom:
                    step = _pick_step(
                        _SCALE_UP_PLAN,
                        active_cfg,
                        state.get("overrides") or {},
                        pinned,
                        effective_bg_slots=effective_bg_slots,
                    )
                    if step is not None:
                        actuator, before_val, after_val, new_overrides = step
                        reason = (
                            f"queue demand {metrics['waiting_share']:.0%} and busy/throttled "
                            f"{metrics['throttled_or_busy_share']:.0%} with clear host headroom"
                        )
                        findings.append(ScanFinding(
                            fingerprint=f"{PLUGIN_ID}:scale_up:{actuator}:{before_val}->{after_val}:{seq + 1}:{state_nonce}",
                            plugin_id=PLUGIN_ID,
                            title=f"Scale up {actuator} ({before_val} -> {after_val})",
                            summary=reason,
                            severity="low",
                            kind="scale_up",
                            evidence={
                                "action": "scale_up",
                                "actuator": actuator,
                                "before": before_val,
                                "after": after_val,
                                "new_overrides": new_overrides,
                                "metrics": metrics,
                                "cooldown_min": cooldown_min,
                                "degraded_no_sysmon": degraded_no_sysmon,
                                "reason": reason,
                            },
                            needs_agent=False,
                            auto_fixable=True,
                        ))
                    elif metrics["waiting_share"] >= 0.60 and metrics["skipped_total"] > 0:
                        # All Tier-1 actuators saturated or user-pinned while queue remains backed up.
                        findings.append(ScanFinding(
                            fingerprint=f"{PLUGIN_ID}:bottleneck:tier1_saturated",
                            plugin_id=PLUGIN_ID,
                            title="Persistent scheduling bottleneck with Tier-1 actuators at limit or pinned",
                            summary=(
                                f"Queue waiting share is {metrics['waiting_share']:.0%} "
                                f"({metrics['skipped_total']} skipped starts) while all unpinned Tier-1 "
                                "actuators are already at their safety envelope ceiling."
                            ),
                            severity="medium",
                            kind="persistent_bottleneck",
                            evidence={
                                "metrics": metrics,
                                "pinned": sorted(pinned),
                                "degraded_no_sysmon": degraded_no_sysmon,
                            },
                            needs_agent=False,
                            auto_fixable=False,
                        ))

        # 4. Tier-2 review proposals for sustained external interferers (never auto-applied)
        for info in sustained_interferers:
            pname = info["name"]
            findings.append(ScanFinding(
                fingerprint=f"{PLUGIN_ID}:interferer:{pname.lower()}",
                plugin_id=PLUGIN_ID,
                title=(
                    f"Sustained external interferer: {pname} "
                    f"(peak {info['peak_rss_gib']:.1f} GiB RSS, {info['peak_cpu_pct']:.1f}% CPU)"
                ),
                summary=(
                    f"External process {pname} exceeded resource thresholds across "
                    f"{info['samples']} sysmon samples in the last {window_min} min; "
                    "review host exclusions or restart the interferer."
                ),
                severity="high",
                kind="external_interferer",
                evidence={
                    "process": pname,
                    "samples": info["samples"],
                    "peak_rss_gib": info["peak_rss_gib"],
                    "peak_cpu_pct": info["peak_cpu_pct"],
                    "degraded_no_sysmon": degraded_no_sysmon,
                },
                needs_agent=False,
                auto_fixable=False,
            ))

        return findings

    def build_deferred_task(self, ctx: Any, findings: list[ScanFinding]) -> DeferredTask | None:
        return None

    def collect_proposals(
        self, ctx: Any, findings: list[ScanFinding], runner_result: Any = None
    ) -> list[Proposal]:
        out: list[Proposal] = []
        for f in findings:
            is_tier1 = f.kind in ("scale_up", "scale_down", "canary_rollback", "canary_kept") and f.auto_fixable
            tier = "tier1_auto" if is_tier1 else "tier2_review"
            impact = 3.0 if f.kind in ("canary_rollback", "external_interferer") else 2.0
            out.append(Proposal(
                fingerprint=f.fingerprint,
                plugin_id=PLUGIN_ID,
                title=f.title,
                summary=f.summary,
                risk_tier=tier,
                impact=impact,
                confidence=0.95 if is_tier1 else 0.85,
                review_effort=0.5 if is_tier1 else 1.5,
                evidence_refs=(),
                payload={"kind": f.kind, **copy.deepcopy(f.evidence)},
            ))
        return out

    def apply(self, ctx: Any, proposal: Proposal) -> ApplyResult:
        pid = proposal.resolved_id()
        if proposal.risk_tier != "tier1_auto":
            return ApplyResult(
                ok=False,
                skipped=[pid],
                detail={"reason": "only tier1_auto proposals are auto-applicable"},
            )
        sr = _state_root(ctx)
        if sr is None:
            return ApplyResult(ok=False, errors=["state_root missing in ctx"])

        now = _now_utc(ctx)
        ts = _iso(now)
        now_ms = _to_epoch_ms(now)
        payload = dict(proposal.payload or {})
        action = str(payload.get("action") or "")
        if action not in ("scale_up", "scale_down", "rollback", "kept"):
            return ApplyResult(ok=False, errors=[f"unsupported tuner action: {action!r}"])

        degraded_no_sysmon = bool(payload.get("degraded_no_sysmon", False))
        metrics = dict(payload.get("metrics") or {})
        reason = str(payload.get("reason") or proposal.summary or action)
        pcfg = _plugin_cfg(ctx)

        try:
            with _state_lock(sr):
                state = load_tuner_state(sr)
                old_overrides = copy.deepcopy(state.get("overrides") or {})
                seq = int(state.get("seq") or 0) + 1

                if action in ("scale_up", "scale_down"):
                    actuator = str(payload.get("actuator") or "")
                    pinned = autopilot_config.user_pinned_keys(sr)
                    if actuator and actuator in pinned:
                        return ApplyResult(
                            ok=False,
                            skipped=[pid],
                            detail={"reason": f"actuator {actuator!r} is pinned in autopilot.json"},
                        )
                    new_overrides = autopilot_config.sanitize_tuner_overrides(payload.get("new_overrides"))
                    cd_min = int(payload.get("cooldown_min") or pcfg["cooldown_min"])
                    next_state = {
                        "schema": 1,
                        "overrides": new_overrides,
                        "previous_overrides": old_overrides,
                        "applied_at": ts,
                        "applied_ts_ms": now_ms,
                        "cooldown_until": _iso(now + dt.timedelta(minutes=cd_min)),
                        "canary_pending": action == "scale_up",
                        "baseline_metrics": metrics if action == "scale_up" else {},
                        "last_action": action,
                        "seq": seq,
                    }
                    _save_tuner_state_unlocked(sr, next_state)
                    _append_history_unlocked(sr, {
                        "schema": 1,
                        "ts": ts,
                        "action": action,
                        "actuator": actuator or None,
                        "before": payload.get("before"),
                        "after": payload.get("after"),
                        "overrides_before": old_overrides,
                        "overrides_after": new_overrides,
                        "metrics": metrics,
                        "degraded_no_sysmon": degraded_no_sysmon,
                        "reason": reason,
                    })
                    return ApplyResult(
                        ok=True,
                        applied=[pid],
                        detail={"action": action, "actuator": actuator, "overrides": new_overrides},
                    )

                if action == "rollback":
                    restored = autopilot_config.sanitize_tuner_overrides(state.get("previous_overrides"))
                    cd_min = int(payload.get("cooldown_min") or (pcfg["cooldown_min"] * 2))
                    next_state = {
                        "schema": 1,
                        "overrides": restored,
                        "previous_overrides": {},
                        "applied_at": ts,
                        "applied_ts_ms": now_ms,
                        "cooldown_until": _iso(now + dt.timedelta(minutes=cd_min)),
                        "canary_pending": False,
                        "baseline_metrics": {},
                        "last_action": "rollback",
                        "seq": seq,
                    }
                    _save_tuner_state_unlocked(sr, next_state)
                    _append_history_unlocked(sr, {
                        "schema": 1,
                        "ts": ts,
                        "action": "rollback",
                        "actuator": None,
                        "before": old_overrides,
                        "after": restored,
                        "overrides_before": old_overrides,
                        "overrides_after": restored,
                        "metrics": metrics,
                        "degraded_no_sysmon": degraded_no_sysmon,
                        "reason": reason,
                    })
                    return ApplyResult(
                        ok=True,
                        applied=[pid],
                        detail={"action": "rollback", "overrides": restored, "cooldown_min": cd_min},
                    )

                # action == "kept"
                next_state = {
                    **state,
                    "canary_pending": False,
                    "last_action": "kept",
                    "seq": seq,
                }
                _save_tuner_state_unlocked(sr, next_state)
                _append_history_unlocked(sr, {
                    "schema": 1,
                    "ts": ts,
                    "action": "kept",
                    "actuator": None,
                    "before": old_overrides,
                    "after": old_overrides,
                    "overrides_before": old_overrides,
                    "overrides_after": old_overrides,
                    "metrics": metrics,
                    "degraded_no_sysmon": degraded_no_sysmon,
                    "reason": reason,
                })
                return ApplyResult(
                    ok=True,
                    applied=[pid],
                    detail={"action": "kept", "overrides": old_overrides},
                )
        except (OSError, PermissionError, ValueError) as exc:
            return ApplyResult(ok=False, errors=[f"{type(exc).__name__}: {exc}"])


PROVIDER = SchedulingTunerPlugin()
