"""Slot sizing: the effective `slots.<kind>` limit, fixed or automatic (standard library only).

`slots.<kind>` in the autopilot config is an integer (a fixed limit, exactly as before) or an
object `{"mode": "auto", "min": N, "max": M, ...tuning}`. For auto the limit is computed when
needed:

    effective = clamp(min(max, device, feedback, quota), lower=min)

- device: `floor((RAM - reserve_gib) / per_run_gib)`. `per_run_gib` is the p90 of the measured peak
  memory of the last `history` finished runs of that kind (`run-usage.jsonl`), or the
  `default_run_gib` estimate until `min_samples` runs were measured. RAM comes from the admission
  readings (`ram`); without it the layer does not bind.
- feedback: an additive-increase, multiplicative-decrease level kept in `slot-sizing.json`. It starts
  at `min`. A tick counts as healthy only when it admits with no early pressure sign, the kind had
  demand (its running plus startable waiting count exceeds the level) and at least `grow_window_min`
  (default 5 min, independent of `admission.swap_window_min`) passed since the last counted healthy
  tick; idle ticks and wake bursts neither count nor reset. `grow_after_ticks` healthy ticks in a
  row raise the level by one (up to `max`). An early sign (`admission.early_pressure`) halves it
  immediately (down to `min`); a denied admission without early pressure halves it after 2
  consecutive denied ticks, resetting the count.
- quota: the caller's cap (core must not know the scheduler); any value at or below `min` means "stay
  at `min`". Background only. `None` means no cap.

Running runs are never stopped: this only gates new starts. Reads never write; only
`limit(..., record=True)` (the autopilot tick) and `sample_runs` write, atomically, mode `0600`,
and refuse symlinks. The OS read of a run's memory belongs to the platform adapter's optional
`process_rss(pids)`; without it nothing is measured and the estimates apply. Peaks are sampled once
per tick, so they are lower bounds of the true peak; samples of a run that leaves `running` and
comes back (wait, resume) merge into one record holding the largest peak.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any

from . import admission, autopilot_config

STATE_NAME = "slot-sizing.json"
USAGE_NAME = "run-usage.jsonl"
USAGE_KEEP = 200  # records kept per kind in run-usage.jsonl
GIB = 1024 ** 3
BOUNDS = ("max", "device", "feedback", "quota")  # tie-break order when naming the binding layer


def state_path(state_root: Path | str) -> Path:
    return Path(state_root) / "workflow" / STATE_NAME


def usage_path(state_root: Path | str) -> Path:
    return Path(state_root) / "workflow" / USAGE_NAME


# -- config -----------------------------------------------------------------------------------


def _config(state_root: Path | str, config: dict[str, Any] | None) -> dict[str, Any]:
    if config is not None:
        return config
    try:
        return autopilot_config.load(state_root)
    except autopilot_config.AutopilotConfigError:
        return autopilot_config.DEFAULTS


def spec(kind: str, config: dict[str, Any]) -> dict[str, Any]:
    """The normalised `slots.<kind>` setting (`autopilot_config.parse_slot`); the default when unset."""
    default = autopilot_config.DEFAULTS["slots"].get(kind, 1)
    value = (config.get("slots") or {}).get(kind)
    return autopilot_config.parse_slot(kind, default if value is None else value)  # null means unset


def any_auto(config: dict[str, Any]) -> bool:
    """True when at least one slot kind is in auto mode (otherwise the tick has nothing to size or measure)."""
    for kind in autopilot_config.DEFAULTS["slots"]:
        try:
            if spec(kind, config)["mode"] == "auto":
                return True
        except autopilot_config.AutopilotConfigError:
            continue  # an unreadable kind fails where it is used, not here
    return False


def is_enabled(kind: str, config: dict[str, Any]) -> bool:
    """True when `kind` can ever run: a positive fixed limit, or an auto `max` above zero."""
    s = spec(kind, config)
    return (s["n"] if s["mode"] == "fixed" else s["max"]) > 0


# -- state files ------------------------------------------------------------------------------


def _read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or path.parent.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _atomic_write(path: Path, text: str) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise OSError(f"refusing to write through a symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".slot-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _load_state(state_root: Path | str) -> dict[str, Any]:
    data = _read_json(state_path(state_root))
    levels, peaks = data.get("levels"), data.get("peaks")
    data["levels"] = {k: v for k, v in (levels if isinstance(levels, dict) else {}).items()
                      if isinstance(v, dict) and _is_int(v.get("level")) and _is_int(v.get("healthy"))}
    data["peaks"] = {k: v for k, v in (peaks if isinstance(peaks, dict) else {}).items()
                     if isinstance(v, dict) and isinstance(v.get("kind"), str) and _is_int(v.get("peak_bytes"))}
    return data


def _save_state(state_root: Path | str, state: dict[str, Any]) -> None:
    _atomic_write(state_path(state_root), json.dumps(state, sort_keys=True) + "\n")


def _cap_per_kind(usage: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The newest USAGE_KEEP records of each kind, in file order (one busy kind cannot evict another)."""
    seen: dict[str, int] = {}
    keep: list[dict[str, Any]] = []
    for u in reversed(usage):
        seen[u["kind"]] = seen.get(u["kind"], 0) + 1
        if seen[u["kind"]] <= USAGE_KEEP:
            keep.append(u)
    return keep[::-1]


def _usage(state_root: Path | str) -> list[dict[str, Any]]:
    path = usage_path(state_root)
    if path.is_symlink() or path.parent.is_symlink():
        return []
    out: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            item = json.loads(line)
            out.append({"kind": str(item["kind"]), "run_id": str(item["run_id"]),
                        "peak_bytes": int(item["peak_bytes"]), "ended_at": item.get("ended_at")})
        except (ValueError, KeyError, TypeError):
            continue
    return out


# -- device capacity --------------------------------------------------------------------------


def p90(values: list[int]) -> int:
    """Nearest-rank 90th percentile (the largest value when there are fewer than ten)."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.9 * len(ordered)) - 1)]


def _per_run(kind: str, s: dict[str, Any], state_root: Path | str) -> dict[str, Any]:
    peaks = [u["peak_bytes"] for u in _usage(state_root) if u["kind"] == kind and u["peak_bytes"] > 0]
    peaks = peaks[-int(s["history"]):]
    if len(peaks) >= int(s["min_samples"]):
        return {"per_run_gib": p90(peaks) / GIB, "samples": len(peaks), "estimated": False}
    return {"per_run_gib": float(s["default_run_gib"]), "samples": len(peaks), "estimated": True}


def _device(kind: str, s: dict[str, Any], readings: dict[str, Any], state_root: Path | str) -> dict[str, Any]:
    info = _per_run(kind, s, state_root)
    ram = readings.get("ram")
    info.update({"reserve_gib": s["reserve_gib"], "ram_gib": None, "limit": None})
    if isinstance(ram, (int, float)) and not isinstance(ram, bool) and ram > 0 and info["per_run_gib"] > 0:
        info["ram_gib"] = ram / GIB
        info["limit"] = max(0, math.floor((ram / GIB - float(s["reserve_gib"])) / info["per_run_gib"]))
    return info


# -- feedback ---------------------------------------------------------------------------------


def _entry(state: dict[str, Any], kind: str, s: dict[str, Any]) -> dict[str, Any]:
    """The kind's feedback entry, its level clamped to the configured range (a new kind starts at min)."""
    raw = state["levels"].get(kind) or {"level": int(s["min"]), "healthy": 0}
    last = raw.get("last_healthy")
    unhealthy = raw.get("unhealthy")
    return {
        "level": max(int(s["min"]), min(int(s["max"]), raw["level"])),
        "healthy": max(0, raw["healthy"]),
        "unhealthy": max(0, unhealthy) if _is_int(unhealthy) else 0,
        "last_healthy": last if isinstance(last, (int, float)) and not isinstance(last, bool) else None,
    }


def _level(state: dict[str, Any], kind: str, s: dict[str, Any]) -> tuple[int, int]:
    entry = _entry(state, kind, s)
    return entry["level"], entry["healthy"]


def _feedback_step(entry: dict[str, Any], s: dict[str, Any], *, good: bool, demand: bool, t_now: float,
                   window_s: float, immediate_pressure: bool = False) -> dict[str, Any]:
    """One tick of the AIMD level. Early pressure halves immediately; a denied admission without
    early pressure halves only after 2 consecutive denied ticks. A good tick resets `unhealthy` and
    counts toward growth only with demand and not within `window_s` of the last counted one."""
    level, healthy, last = entry["level"], entry["healthy"], entry.get("last_healthy")
    unhealthy = max(0, int(entry.get("unhealthy") or 0))
    if immediate_pressure:
        return {"level": max(int(s["min"]), level // 2), "healthy": 0, "unhealthy": 0, "last_healthy": last}
    if not good:
        unhealthy += 1
        if unhealthy >= 2:
            return {"level": max(int(s["min"]), level // 2), "healthy": 0, "unhealthy": 0, "last_healthy": last}
        return {"level": level, "healthy": healthy, "unhealthy": unhealthy, "last_healthy": last}
    if not demand or (last is not None and 0 <= t_now - last < window_s):
        return {**entry, "unhealthy": 0} if unhealthy else entry
    healthy += 1
    if healthy >= int(s["grow_after_ticks"]):
        level, healthy = min(int(s["max"]), level + 1), 0
    return {"level": level, "healthy": healthy, "unhealthy": 0, "last_healthy": t_now}


# -- the limit --------------------------------------------------------------------------------


def _explain(kind: str, s: dict[str, Any], state: dict[str, Any], readings: dict[str, Any],
             state_root: Path | str, quota_cap: int | None,
             *, device: dict[str, Any] | None = None) -> dict[str, Any]:
    if s["mode"] == "fixed":
        return {"kind": kind, "mode": "fixed", "effective": s["n"], "bound": "fixed", "layers": {"fixed": s["n"]}}
    level, healthy = _level(state, kind, s)
    if device is None:
        device = _device(kind, s, readings, state_root)
    layers: dict[str, int | None] = {
        "max": int(s["max"]), "device": device["limit"], "feedback": level,
        "quota": int(quota_cap) if kind == "background" and quota_cap is not None else None}
    active = {name: v for name, v in layers.items() if v is not None}
    raw = min(active.values())
    lowest = next(name for name in BOUNDS if active.get(name) == raw)
    effective = max(int(s["min"]), min(int(s["max"]), raw))
    bound = lowest if raw >= int(s["min"]) else "min"
    return {"kind": kind, "mode": "auto", "effective": effective, "bound": bound, "lowest": lowest,
            "min": int(s["min"]), "max": int(s["max"]), "layers": layers, "device": device,
            "feedback": {"level": level, "healthy": healthy, "grow_after_ticks": int(s["grow_after_ticks"])}}


def explain(kind: str, *, state_root: Path | str, config: dict[str, Any] | None = None,
            readings: dict[str, Any] | None = None, quota_cap: int | None = None) -> dict[str, Any]:
    """The effective limit and why: mode, binding layer (`max`, `device`, `feedback`, `quota`, `min`,
    `fixed`) and the numbers of every layer. Writes nothing."""
    cfg = _config(state_root, config)
    s = spec(kind, cfg)
    if s["mode"] == "auto" and readings is None:
        readings = admission.read_readings(state_root)
    return _explain(kind, s, _load_state(state_root), readings or {}, state_root, quota_cap)


def limit_detail(kind: str, *, state_root: Path | str, config: dict[str, Any] | None = None,
                 readings: dict[str, Any] | None = None, quota_cap: int | None = None,
                 record: bool = False, now: Any = None, admitted: bool | None = None,
                 running: int | None = None, waiting: int = 0,
                 early_pressure_signs: list[str] | None = None) -> dict[str, Any]:
    """Like `limit`, returning the full explain dict plus AIMD transition metadata.

    When `record=True` in auto mode, includes `level_before`, `level_after`, `event`
    (`grow`|`halve`|`hold`), `early_pressure`, `running`, and `waiting`.
    """
    cfg = _config(state_root, config)
    s = spec(kind, cfg)
    if s["mode"] == "fixed":
        return {
            "kind": kind, "mode": "fixed", "effective": int(s["n"]), "bound": "fixed",
            "layers": {"fixed": int(s["n"])}, "healthy": None,
            "level_before": None, "level_after": None, "event": "hold",
            "early_pressure": [], "running": running, "waiting": int(waiting),
        }
    if readings is None:
        readings = admission.read_readings(state_root)
    state = _load_state(state_root)
    entry = _entry(state, kind, s)
    level_before = entry["level"]
    level_after = level_before
    signs: list[str] = []
    device_info = _device(kind, s, readings, state_root)
    if record:
        adm = cfg.get("admission") or autopilot_config.DEFAULTS["admission"]
        signs = (
            list(early_pressure_signs)
            if early_pressure_signs is not None
            else admission.early_pressure(adm, readings, state_root, now)
        )
        raw_gw = s.get("grow_window_min")
        try:
            gw_min = float(raw_gw) if raw_gw is not None else min(float(adm.get("swap_window_min") or 15), 5.0)
            if not math.isfinite(gw_min) or gw_min <= 0:
                gw_min = 5.0
        except (TypeError, ValueError):
            gw_min = 5.0
        window_s = gw_min * 60
        demand = running is None or running + int(waiting) > entry["level"]
        # Only the feedback level may be the reason runs are held back: while the device or the quota
        # allows no more than the level, growing it would just store a jump for later.
        others = [v for v in (device_info["limit"],
                              quota_cap if kind == "background" else None) if v is not None]
        demand = demand and (not others or min(others) > entry["level"])
        next_entry = _feedback_step(
            entry, s, good=admitted is not False and not signs, demand=demand,
            t_now=admission.epoch(now), window_s=window_s, immediate_pressure=bool(signs),
        )
        state["levels"][kind] = next_entry
        level_after = next_entry["level"]
        try:
            _save_state(state_root, state)
        except OSError:
            pass  # the level still applies for this call; the next tick tries again
    info = _explain(kind, s, state, readings, state_root, quota_cap, device=device_info)
    event = "grow" if level_after > level_before else ("halve" if level_after < level_before else "hold")
    info["level_before"] = level_before
    info["level_after"] = level_after
    info["event"] = event
    info["healthy"] = info["feedback"]["healthy"]
    info["early_pressure"] = signs
    info["running"] = running
    info["waiting"] = int(waiting)
    return info


def limit(kind: str, *, state_root: Path | str, config: dict[str, Any] | None = None,
          readings: dict[str, Any] | None = None, quota_cap: int | None = None, record: bool = False,
          now: Any = None, admitted: bool | None = None, running: int | None = None,
          waiting: int = 0) -> int:
    """The effective slot limit for `kind`.

    An integer config returns the integer, with no readings and no state. With `record=True` (the
    autopilot tick only) the feedback level is updated first from `readings` and `admitted` (the
    admission decision of this tick; `None` counts as admitted), `running` (runs of this kind
    running now; `None` means unknown, so demand is assumed) and `waiting` (how many startable
    items or queued runs wait for this kind). The tick has demand only when `running + waiting`
    exceeds the current level. `readings` default to a fresh admission reading when an auto limit needs them.
    """
    return int(limit_detail(
        kind, state_root=state_root, config=config, readings=readings, quota_cap=quota_cap,
        record=record, now=now, admitted=admitted, running=running, waiting=waiting,
    )["effective"])


def label(info: dict[str, Any]) -> str:
    """One status fragment, e.g. `auto: bound by device`; `fixed` for an integer config."""
    if info["mode"] == "fixed":
        return "fixed"
    if info["bound"] == "min":  # the floor applies because a lower layer wanted less: say which
        return f"auto: bound by min ({info['lowest']})"
    return f"auto: bound by {info['bound']}"


# -- measuring run cost -----------------------------------------------------------------------


def sample_runs(state_root: Path | str, running: list[dict[str, Any]], *, reader: Any = None,
                now: Any = None) -> dict[str, Any]:
    """One measuring pass of the tick.

    `running` is every `running` run of this host: dicts with `run_id`, `kind` (slot kind) and `pid`
    (or None). Each pid's resident memory is read through the reader's optional `process_rss(pids)`
    and the per-run maximum kept; a run that is no longer in `running` has its peak appended to
    `run-usage.jsonl` (kind, run_id, peak_bytes, ended_at). A reader without `process_rss` measures
    nothing (peaks of ended runs are still settled). Returns `{"sampled": n, "settled": n}`.
    """
    state = _load_state(state_root)
    peaks = state["peaks"]
    pids = sorted({int(r["pid"]) for r in running if r.get("pid")})
    rss: dict[int, int] = {}
    if pids:
        try:
            if reader is None:
                reader = admission.load_reader()
            fn = getattr(reader, "process_rss", None)
            rss = dict(fn(pids)) if callable(fn) else {}
        except Exception:  # noqa: BLE001 - no measurement is not an error
            rss = {}
    sampled = 0
    for r in running:
        value = rss.get(int(r["pid"])) if r.get("pid") else None
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            entry = peaks.get(r["run_id"]) or {"kind": r["kind"], "peak_bytes": 0}
            peaks[r["run_id"]] = {"kind": r["kind"], "peak_bytes": max(int(entry["peak_bytes"]), value)}
            sampled += 1
    live = {r["run_id"] for r in running}
    ended = [(run_id, p) for run_id, p in peaks.items() if run_id not in live]
    ended_at = admission.epoch(now)
    if ended:
        usage = _usage(state_root)
        for run_id, p in ended:
            earlier = [u["peak_bytes"] for u in usage if u["run_id"] == run_id]  # the run came back after a wait
            usage = [u for u in usage if u["run_id"] != run_id] + [
                {"kind": p["kind"], "run_id": run_id, "peak_bytes": max([p["peak_bytes"], *earlier]),
                 "ended_at": ended_at}]
            del peaks[run_id]
        try:
            _atomic_write(usage_path(state_root), "".join(
                json.dumps(u, sort_keys=True) + "\n" for u in _cap_per_kind(usage)))
        except OSError:
            return {"sampled": sampled, "settled": 0}
    if sampled or ended:
        try:
            _save_state(state_root, state)
        except OSError:
            pass
    return {"sampled": sampled, "settled": len(ended)}
