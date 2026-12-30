"""Machine-level autopilot config: <state-root>/config/autopilot.json (standard library only)."""

from __future__ import annotations

import copy
import json
import math
import os
import platform
import socket
from pathlib import Path
from typing import Any

# Note: `resume.max_attempts` bounds crash-resume only (interrupted runs). Quota waits,
# their attempt counts and jitter belong to `delivery.scheduling.auto_continue`.
DEFAULTS: dict[str, Any] = {
    "enabled": False,
    # D-02a97955: background dev runs run unsandboxed inside their remote-stripped clone by default;
    # set true to opt back into host sandbox isolation.
    "sandbox": False,
    "slots": {"background": 1, "chat": 2, "scheduled": 1},
    "admission": {
        # D-9d1085dc: enabled by default for crash protection; set false to disable system checks.
        "enabled": True,
        "disk_free_min_gib": 30,
        "disk_free_min_pct": 10,
        "compressed_max_pct_of_ram": None,
        "swap_growth_gib": 1,
        "swap_window_min": 15,
        "swap_used_max_gib": 12,
        # D-47d31506: load-average gates disabled by default; set numeric thresholds to opt in.
        "load_max_per_core": None,
        "load_extreme_per_core": None,
        "thermal_pause_level": 3,
        "thermal_resume_level": 1,
        "thermal_throttle_level": 2,
        "cpu_stale_sec": 120,
        "cpu_pause_pct": 85.0,
        "cpu_resume_pct": 65.0,
        "cpu_consecutive_samples": 2,
        "cpu_step_down_pct": 75.0,
        "cpu_step_down_slots": 2,
        "compressed_throttle_pct_of_ram": 55,
        "starvation_threshold_min": 30,
        "starvation_cooldown_min": 60,
        "boot_cooldown_sec": 240,
        "pause_on_pressure": "critical",
    },
    "resume": {"max_attempts": 3},
    # Auto-continue bounds resuming a `ready` run that still lists unfinished `left` items
    # or failed self-apply/accept checks (`check_failed`, `review_must_fix`) before opening H4.
    "auto_continue": {"enabled": True, "max_attempts": 3},
    "models": {},
    "ceiling": "T1",
    "gates": {},
    "outlets": ["local"],
    # Per-outlet settings, keyed by outlet name; each outlet sees only its own entry.
    "outlet_settings": {},
    "notify_policy": None,
    "hitl_notice_ttl_days": 7,
    "suggestion_archive_ttl_days": 30,
    "intake_collect_enabled": True,
    "intake_collect_interval_seconds": 600,
    "prep_max_concurrent": 2,
    "prep_max_context_repos": 8,
    "diagnose_max_concurrent": 1,
    "diagnose_timeout_sec": 600,
    "diagnose_wait_cap_ticks": 3,
    "max_diagnose_attempts": 1,
    "max_replans": 2,
    "self_apply": {
        "max_parallel": 3,
        "use_pueue": False,
        "qos": False,
    },
    "batched_full_suite": {
        "enabled": True,
        "interval_s": 300,
    },
    "worktree_gc": {
        "enabled": True,
        "interval_s": 21600,
        "roots": [],
        "stale_days": 21,
        "artifact_strip_days": 7,
        "budget_s": 30,
        "max_actions": 10,
    },
    "reconcile_merged": {
        "enabled": True,
        "interval_s": 21600,
        "min_age_hours": 24,
        "commit_window": 1000,
    },
    "telemetry_triage": {
        "enabled": True,
        "interval_s": 3600,
        "priority": "P3",
        "stale_days": 30,
        "disabled_hosts": [],
        "auto_promote_repos": ["loome"],
        "proposal_kinds": ["permission", "nudge", "decision_conflict"],
        "min_cluster_items": 1,
        "max_active_clusters": 1,
    },
    "evolve": {
        "enabled": True,
        "interval_s": 86400,
        "idle_only": True,
    },
    # Per-host channel bot gate (WI-961b74aa): disabled by default so primary machines
    # do not connect to the same bot channel and compete for stream messages.
    "bot": {
        "enabled": None,
        "enabled_hosts": [],
    },
    # Unified weight budget override across BG (1), self_apply (1), batched_full_suite (2).
    # None defaults to max(effective_bg_slot_limit, self_apply.max_parallel, 1).
    "weight_budget": None,
    # Lower OS scheduling priority for deferrable maintenance subprocesses where supported.
    # Main-path background runs and self-apply keep their normal scheduling priority.
    "maintenance_qos": True,
    # Soft per-tick time budget (seconds) for non-critical synchronous sync/maintenance phases.
    # None or 0 disables yielding.
    "tick_sync_budget_sec": 45,
    "maintenance": {
        "enabled": True,
        "digest_cap": 5,
        "max_per_tick": 1,
        "yield_when_busy": True,
        "auto_apply_tier1": True,
    },
}

# Single-source-of-truth Tier-1 runtime actuator allowlist and hard safety envelopes
# for `<state-root>/workflow/tuner-overrides.json` (WI-02f44072 / D-b316daef).
# Any key outside this allowlist (including all Tier-3 safety redlines such as
# disk_free_min_*, pause_on_pressure, swap_*, thermal_pause_level, thermal_resume_level,
# boot_cooldown_sec, enabled, sandbox, gates, ceiling) is strictly stripped.
TUNER_TIER1_ENVELOPES: dict[str, dict[str, Any]] = {
    "slots.background.min": {"type": "int", "min": 1, "max": 3},
    "slots.background.max": {"type": "int", "min": 2, "max": 6},
    "weight_budget": {"type": "int", "min": 2, "max": 6},
    "self_apply.max_parallel": {"type": "int", "min": 1, "max": 4},
    "admission.cpu_step_down_pct": {"type": "float", "min": 65.0, "max": 85.0},
    "admission.cpu_pause_pct": {"type": "float", "min": 80.0, "max": 92.0},
    "admission.cpu_resume_pct": {"type": "float", "min": 55.0, "max": 80.0},
}
TUNER_OVERRIDES_NAME = "tuner-overrides.json"


class AutopilotConfigError(ValueError):
    """The config file exists but cannot be used."""


class AutopilotConfigSymlinkError(AutopilotConfigError):
    """The config path (or its directory) is a symlink; refused."""


_SECTION_TYPES = {
    "enabled": bool, "sandbox": bool, "slots": dict, "admission": dict, "resume": dict, "auto_continue": dict,
    "models": dict,
    "ceiling": str, "gates": dict, "outlets": list, "outlet_settings": dict,
    "intake_collect_enabled": bool, "self_apply": dict, "batched_full_suite": dict,
    "worktree_gc": dict, "reconcile_merged": dict, "telemetry_triage": dict, "evolve": dict, "bot": dict, "maintenance_qos": bool, "maintenance": dict,
}


SLOT_AUTO_KEYS = {
    "mode": str, "min": int, "max": int, "reserve_gib": (int, float), "default_run_gib": (int, float),
    "grow_after_ticks": int, "grow_window_min": (int, float), "history": int, "min_samples": int,
}
# Tuning defaults for `{"mode": "auto"}`; the per-run estimate is used until `min_samples` runs were measured.
SLOT_AUTO_DEFAULTS: dict[str, Any] = {
    "reserve_gib": 16, "grow_after_ticks": 3, "grow_window_min": 5, "history": 20, "min_samples": 3,
}
# One explicit estimate per default slot kind (GiB of peak resident memory per run).
SLOT_DEFAULT_RUN_GIB = {"background": 6, "chat": 2, "scheduled": 4}


def parse_slot(kind: str, value: Any) -> dict[str, Any]:
    """Normalise one `slots.<kind>` value: `{"mode": "fixed", "n": N}` or the full auto settings.

    An integer is the fixed limit (unchanged behaviour). An object needs `"mode": "auto"` and `max`;
    `min` defaults to the kind's default limit. Raises AutopilotConfigError with the reason.
    """
    where = f"slots.{kind}"
    if not isinstance(value, dict):
        try:  # the fixed form keeps exactly what `int()` accepted before auto existed ("2", 2.0, true)
            return {"mode": "fixed", "n": int(value)}
        except (TypeError, ValueError, OverflowError):
            raise AutopilotConfigError(f"{where} must be an integer or an object with mode \"auto\", "
                                       f"got {value!r}") from None
    for key, item in value.items():
        want = SLOT_AUTO_KEYS.get(key)
        if want is None:
            raise AutopilotConfigError(f"{where}: unknown key {key!r} (allowed: {', '.join(SLOT_AUTO_KEYS)})")
        if isinstance(item, bool) or not isinstance(item, want):
            raise AutopilotConfigError(f"{where}.{key} has the wrong type: {item!r}")
    if value.get("mode") != "auto":
        raise AutopilotConfigError(f"{where}.mode must be \"auto\" (use a plain integer for a fixed limit)")
    if "max" not in value:
        raise AutopilotConfigError(f"{where}.max is required in auto mode")
    out = {**SLOT_AUTO_DEFAULTS, "default_run_gib": SLOT_DEFAULT_RUN_GIB.get(kind, 4),
           "min": DEFAULTS["slots"].get(kind, 1), **value}
    if out["min"] < 0 or out["max"] < out["min"]:
        raise AutopilotConfigError(f"{where}: need 0 <= min <= max, got min={out['min']} max={out['max']}")
    for key in ("grow_after_ticks", "history", "min_samples"):
        if out[key] < 1:
            raise AutopilotConfigError(f"{where}.{key} must be at least 1")
    if out["reserve_gib"] < 0 or out["default_run_gib"] <= 0:
        raise AutopilotConfigError(f"{where}: reserve_gib must be >= 0 and default_run_gib > 0")
    if not math.isfinite(out["grow_window_min"]) or out["grow_window_min"] <= 0:
        raise AutopilotConfigError(f"{where}.grow_window_min must be a positive finite number")
    return out


def config_path(state_root: Path | str) -> Path:
    return Path(state_root) / "config" / "autopilot.json"


def tuner_overrides_path(state_root: Path | str) -> Path:
    return Path(state_root) / "workflow" / TUNER_OVERRIDES_NAME


def _extract_dotted(raw: dict[str, Any], dotted: str) -> tuple[bool, Any]:
    """Read a dotted actuator key from nested dicts or flat dotted keys (nested takes precedence)."""
    parts = dotted.split(".")
    cur: Any = raw
    found = True
    for part in parts:
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            found = False
            break
    if found:
        return True, cur
    if dotted in raw:
        return True, raw[dotted]
    return False, None


def _set_dotted(target: dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    cur = target
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def sanitize_tuner_overrides(raw: Any) -> dict[str, Any]:
    """Filter and clamp raw tuner overrides to the strict Tier-1 actuator allowlist and envelopes.

    Accepts either a nested dict (e.g. `{"weight_budget": 4, "admission": {"cpu_step_down_pct": 80.0}}`),
    flat dotted keys, or a tuner state envelope `{"schema": 1, "overrides": {...}}`.
    All keys outside `TUNER_TIER1_ENVELOPES` (including Tier-3 safety redlines) are stripped.
    Values with invalid types or non-finite numbers are dropped; numeric values outside the
    envelope are clamped and cross-field invariants are enforced.
    """
    if not isinstance(raw, dict):
        return {}
    if "overrides" in raw:
        inner = raw.get("overrides")
        source = inner if isinstance(inner, dict) else {}
    else:
        source = raw
    if not isinstance(source, dict):
        return {}

    clamped: dict[str, Any] = {}
    for key, spec in TUNER_TIER1_ENVELOPES.items():
        present, val = _extract_dotted(source, key)
        if not present or isinstance(val, bool):
            continue
        want = spec["type"]
        if want == "int":
            if not isinstance(val, int):
                continue
            clamped[key] = max(int(spec["min"]), min(int(spec["max"]), val))
        else:
            if not isinstance(val, (int, float)):
                continue
            fval = float(val)
            if not math.isfinite(fval):
                continue
            clamped[key] = round(max(float(spec["min"]), min(float(spec["max"]), fval)), 2)

    # Enforce cross-field invariants inside the sanitized overlay.
    if "slots.background.min" in clamped and "slots.background.max" in clamped:
        if clamped["slots.background.min"] > clamped["slots.background.max"]:
            clamped["slots.background.min"] = clamped["slots.background.max"]

    eff_pause = float(clamped.get("admission.cpu_pause_pct", DEFAULTS["admission"]["cpu_pause_pct"]))
    if "admission.cpu_resume_pct" in clamped and clamped["admission.cpu_resume_pct"] > eff_pause:
        clamped["admission.cpu_resume_pct"] = eff_pause
    if "admission.cpu_step_down_pct" in clamped and clamped["admission.cpu_step_down_pct"] > eff_pause:
        clamped["admission.cpu_step_down_pct"] = eff_pause

    out: dict[str, Any] = {}
    for key, val in clamped.items():
        _set_dotted(out, key, val)
    return out


def load_tuner_overrides(state_root: Path | str) -> dict[str, Any]:
    """Read and sanitize `<state-root>/workflow/tuner-overrides.json`.

    Refuses symlinks and ignores missing, unreadable, or corrupt files cleanly without raising.
    """
    path = tuner_overrides_path(state_root)
    try:
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            return {}
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            raw = json.loads(fh.read())
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    if "overrides" in raw:
        inner = raw.get("overrides")
        return sanitize_tuner_overrides(inner) if isinstance(inner, dict) else {}
    if "schema" in raw:
        return {}
    return sanitize_tuner_overrides(raw)


def user_pinned_keys(state_root: Path | str) -> set[str]:
    """Return dotted config keys explicitly pinned by the user in `<state-root>/config/autopilot.json`.

    Refuses symlinks and returns an empty set when the file is missing or unreadable.
    When `slots.background` is pinned as a fixed integer, both `slots.background.min` and
    `slots.background.max` are included as pinned.
    """
    path = config_path(state_root)
    try:
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            return set()
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            raw = json.loads(fh.read())
    except (OSError, ValueError):
        return set()
    if not isinstance(raw, dict):
        return set()

    pinned: set[str] = set()

    def _walk(node: dict[str, Any], prefix: str) -> None:
        for k, v in node.items():
            full = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict):
                _walk(v, full)
            else:
                pinned.add(full)

    _walk(raw, "")
    raw_slots = raw.get("slots")
    if isinstance(raw_slots, dict) and "background" in raw_slots and not isinstance(raw_slots["background"], dict):
        pinned.add("slots.background.min")
        pinned.add("slots.background.max")
    return pinned


def _apply_tuner_overlay(
    defaults: dict[str, Any],
    tuner_ov: dict[str, Any],
    user_data: dict[str, Any],
) -> dict[str, Any]:
    """Apply strict 3-layer merge: `DEFAULTS -> validated tuner overrides -> user autopilot.json`."""
    if not tuner_ov:
        return _merge(defaults, user_data)

    prepared_tuner = copy.deepcopy(tuner_ov)
    t_slots = prepared_tuner.get("slots")
    if isinstance(t_slots, dict) and isinstance(t_slots.get("background"), dict):
        t_bg = dict(t_slots["background"])
        u_slots = user_data.get("slots") if isinstance(user_data.get("slots"), dict) else {}
        if "background" in u_slots and not isinstance(u_slots["background"], dict):
            # User pinned a fixed integer limit; drop tuner's background dict cleanly.
            t_slots.pop("background", None)
            if not t_slots:
                prepared_tuner.pop("slots", None)
        else:
            u_bg = u_slots.get("background") if isinstance(u_slots.get("background"), dict) else {}
            if "mode" not in u_bg:
                t_bg["mode"] = "auto"
            if "max" not in t_bg and "max" not in u_bg:
                t_bg["max"] = max(int(t_bg.get("min", 1)), int(TUNER_TIER1_ENVELOPES["slots.background.max"]["min"]))
            if "min" not in t_bg and "min" not in u_bg:
                t_bg["min"] = int(DEFAULTS["slots"]["background"])
            t_slots["background"] = t_bg

    merged = _merge(_merge(defaults, prepared_tuner), user_data)

    # Reconcile cross-field invariants when a tuner-supplied key conflicts with a user-pinned sibling.
    u_slots = user_data.get("slots") if isinstance(user_data.get("slots"), dict) else {}
    u_bg = u_slots.get("background") if isinstance(u_slots.get("background"), dict) else {}
    m_bg = (merged.get("slots") or {}).get("background")
    if isinstance(m_bg, dict):
        t_bg_orig = (tuner_ov.get("slots") or {}).get("background") if isinstance(tuner_ov.get("slots"), dict) else {}
        if isinstance(t_bg_orig, dict):
            if "min" in t_bg_orig and "min" not in u_bg and "max" in u_bg and isinstance(m_bg.get("max"), int):
                if isinstance(m_bg.get("min"), int) and m_bg["min"] > m_bg["max"]:
                    m_bg["min"] = m_bg["max"]
            if "max" in t_bg_orig and "max" not in u_bg and "min" in u_bg and isinstance(m_bg.get("min"), int):
                if isinstance(m_bg.get("max"), int) and m_bg["max"] < m_bg["min"]:
                    m_bg["max"] = m_bg["min"]

    t_adm = tuner_ov.get("admission") if isinstance(tuner_ov.get("admission"), dict) else {}
    u_adm = user_data.get("admission") if isinstance(user_data.get("admission"), dict) else {}
    m_adm = merged.get("admission") if isinstance(merged.get("admission"), dict) else None
    if t_adm and m_adm is not None:
        pause = m_adm.get("cpu_pause_pct")
        if isinstance(pause, (int, float)) and not isinstance(pause, bool):
            pause_f = float(pause)
            if "cpu_resume_pct" in t_adm and "cpu_resume_pct" not in u_adm:
                res = m_adm.get("cpu_resume_pct")
                if isinstance(res, (int, float)) and not isinstance(res, bool) and float(res) > pause_f:
                    m_adm["cpu_resume_pct"] = pause_f
            if "cpu_step_down_pct" in t_adm and "cpu_step_down_pct" not in u_adm:
                sd = m_adm.get("cpu_step_down_pct")
                if isinstance(sd, (int, float)) and not isinstance(sd, bool) and float(sd) > pause_f:
                    m_adm["cpu_step_down_pct"] = pause_f
            if "cpu_pause_pct" in t_adm and "cpu_pause_pct" not in u_adm:
                floor_vals = []
                if "cpu_resume_pct" in u_adm and isinstance(m_adm.get("cpu_resume_pct"), (int, float)) and not isinstance(m_adm.get("cpu_resume_pct"), bool):
                    floor_vals.append(float(m_adm["cpu_resume_pct"]))
                if "cpu_step_down_pct" in u_adm and isinstance(m_adm.get("cpu_step_down_pct"), (int, float)) and not isinstance(m_adm.get("cpu_step_down_pct"), bool):
                    floor_vals.append(float(m_adm["cpu_step_down_pct"]))
                if floor_vals and pause_f < max(floor_vals):
                    m_adm["cpu_pause_pct"] = min(float(TUNER_TIER1_ENVELOPES["admission.cpu_pause_pct"]["max"]), max(floor_vals))

    return merged


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load(state_root: Path | str) -> dict[str, Any]:
    """Defaults deep-merged with validated tuner overrides, then user autopilot.json."""
    path = config_path(state_root)
    if path.is_symlink() or path.parent.is_symlink():
        raise AutopilotConfigSymlinkError(f"autopilot config {path}: refusing to read through a symlink")
    tuner_ov = load_tuner_overrides(state_root)
    if not path.is_file():
        return _apply_tuner_overlay(DEFAULTS, tuner_ov, {})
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
    raw_adm = data.get("admission")
    if isinstance(raw_adm, dict) and "enabled" in raw_adm and not isinstance(raw_adm["enabled"], bool):
        raise AutopilotConfigError(
            f"autopilot config {path}: 'admission.enabled' must be bool, got {type(raw_adm['enabled']).__name__}"
        )
    for kind, value in (data.get("slots") or {}).items():
        if kind not in DEFAULTS["slots"] or not isinstance(value, dict):
            continue  # unknown keys and non-object values load as they always did; use-time code copes
        try:
            parse_slot(kind, value)
        except AutopilotConfigError as exc:
            raise AutopilotConfigError(f"autopilot config {path}: {exc}") from exc
    if "notify_policy" in data and data["notify_policy"] is not None and not isinstance(
            data["notify_policy"], (str, dict, list)):
        raise AutopilotConfigError(f"autopilot config {path}: 'notify_policy' has an unsupported type")
    for ttl_key in ("hitl_notice_ttl_days", "suggestion_archive_ttl_days"):
        if ttl_key in data and data[ttl_key] is not None:
            ttl = data[ttl_key]
            if (isinstance(ttl, bool) or not isinstance(ttl, (int, float))
                    or not math.isfinite(ttl) or ttl < 0
                    or (ttl_key == "suggestion_archive_ttl_days" and ttl > 36500)):
                bound = " in [0, 36500]" if ttl_key == "suggestion_archive_ttl_days" else ""
                raise AutopilotConfigError(
                    f"autopilot config {path}: {ttl_key!r} must be a finite non-negative number{bound} or null"
                )
    if "intake_collect_interval_seconds" in data and data["intake_collect_interval_seconds"] is not None:
        interval = data["intake_collect_interval_seconds"]
        if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not math.isfinite(interval) or interval < 0:
            raise AutopilotConfigError(
                f"autopilot config {path}: 'intake_collect_interval_seconds' must be a finite non-negative number or null"
            )
    for non_neg_key in ("prep_max_concurrent", "prep_max_context_repos"):
        if non_neg_key in data:
            val = data[non_neg_key]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise AutopilotConfigError(
                    f"autopilot config {path}: {non_neg_key!r} must be a non-negative integer"
                )
    for key, lo, hi in (
        ("diagnose_max_concurrent", 0, None),
        ("diagnose_timeout_sec", 30, None),
        ("diagnose_wait_cap_ticks", 1, None),
        ("max_diagnose_attempts", 1, 2),
        ("max_replans", 0, 3),
    ):
        if key in data:
            val = data[key]
            if isinstance(val, bool) or not isinstance(val, int) or val < lo or (hi is not None and val > hi):
                bound = f"in [{lo}, {hi}]" if hi is not None else f">= {lo}"
                raise AutopilotConfigError(
                    f"autopilot config {path}: {key!r} must be an integer {bound}"
                )
    if "worktree_gc" in data:
        wgc = data["worktree_gc"]
        if "enabled" in wgc and not isinstance(wgc["enabled"], bool):
            raise AutopilotConfigError(f"autopilot config {path}: 'worktree_gc.enabled' must be bool")
        if "interval_s" in wgc:
            iv = wgc["interval_s"]
            if isinstance(iv, bool) or not isinstance(iv, (int, float)) or not math.isfinite(iv) or iv < 0:
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'worktree_gc.interval_s' must be a finite non-negative number"
                )
        if "roots" in wgc:
            roots = wgc["roots"]
            if not isinstance(roots, list) or not all(isinstance(r, str) and r.strip() for r in roots):
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'worktree_gc.roots' must be a list of non-empty strings"
                )
        for day_key in ("stale_days", "artifact_strip_days"):
            if day_key in wgc:
                dv = wgc[day_key]
                if isinstance(dv, bool) or not isinstance(dv, (int, float)) or not math.isfinite(dv) or dv <= 0:
                    raise AutopilotConfigError(
                        f"autopilot config {path}: 'worktree_gc.{day_key}' must be a positive finite number"
                    )
        if "budget_s" in wgc and wgc["budget_s"] is not None:
            bs = wgc["budget_s"]
            if isinstance(bs, bool) or not isinstance(bs, (int, float)) or not math.isfinite(bs) or bs < 0:
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'worktree_gc.budget_s' must be a finite non-negative number or null"
                )
        if "max_actions" in wgc and wgc["max_actions"] is not None:
            ma = wgc["max_actions"]
            if isinstance(ma, bool) or not isinstance(ma, int) or ma < 1:
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'worktree_gc.max_actions' must be a positive integer or null"
                )
    if "reconcile_merged" in data:
        rm = data["reconcile_merged"]
        if "enabled" in rm and not isinstance(rm["enabled"], bool):
            raise AutopilotConfigError(f"autopilot config {path}: 'reconcile_merged.enabled' must be bool")
        if "interval_s" in rm:
            iv = rm["interval_s"]
            if isinstance(iv, bool) or not isinstance(iv, (int, float)) or not math.isfinite(iv) or iv < 0:
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'reconcile_merged.interval_s' must be a finite non-negative number"
                )
        if "min_age_hours" in rm:
            mah = rm["min_age_hours"]
            if isinstance(mah, bool) or not isinstance(mah, (int, float)) or not math.isfinite(mah) or mah < 0:
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'reconcile_merged.min_age_hours' must be a finite non-negative number"
                )
        if "commit_window" in rm:
            cw = rm["commit_window"]
            if isinstance(cw, bool) or not isinstance(cw, int) or cw < 1:
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'reconcile_merged.commit_window' must be a positive integer"
                )
    if "evolve" in data:
        ev = data["evolve"]
        if "enabled" in ev and not isinstance(ev["enabled"], bool):
            raise AutopilotConfigError(f"autopilot config {path}: 'evolve.enabled' must be bool")
        if "idle_only" in ev and not isinstance(ev["idle_only"], bool):
            raise AutopilotConfigError(f"autopilot config {path}: 'evolve.idle_only' must be bool")
        if "interval_s" in ev:
            iv = ev["interval_s"]
            if isinstance(iv, bool) or not isinstance(iv, (int, float)) or not math.isfinite(iv) or iv < 0:
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'evolve.interval_s' must be a finite non-negative number"
                )
    if "auto_continue" in data:
        ac = data["auto_continue"]
        if "enabled" in ac and not isinstance(ac["enabled"], bool):
            raise AutopilotConfigError(f"autopilot config {path}: 'auto_continue.enabled' must be bool")
        if "max_attempts" in ac:
            ma = ac["max_attempts"]
            if isinstance(ma, bool) or not isinstance(ma, int) or ma < 0:
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'auto_continue.max_attempts' must be a non-negative integer"
                )
    if "telemetry_triage" in data:
        tt = data["telemetry_triage"]
        if "enabled" in tt and not isinstance(tt["enabled"], bool):
            raise AutopilotConfigError(f"autopilot config {path}: 'telemetry_triage.enabled' must be bool")
        if "interval_s" in tt:
            iv = tt["interval_s"]
            if isinstance(iv, bool) or not isinstance(iv, (int, float)) or not math.isfinite(iv) or iv < 0:
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'telemetry_triage.interval_s' must be a finite non-negative number"
                )
        if "priority" in tt and tt["priority"] not in ("P0", "P1", "P2", "P3"):
            raise AutopilotConfigError(
                f"autopilot config {path}: 'telemetry_triage.priority' must be one of P0, P1, P2, P3"
            )
        for int_key, min_val in (("stale_days", 1), ("min_cluster_items", 1), ("max_active_clusters", 0)):
            if int_key in tt:
                val = tt[int_key]
                if isinstance(val, bool) or not isinstance(val, int) or val < min_val:
                    raise AutopilotConfigError(
                        f"autopilot config {path}: 'telemetry_triage.{int_key}' must be an integer >= {min_val}"
                    )
        for list_key in ("disabled_hosts", "auto_promote_repos", "proposal_kinds"):
            if list_key in tt:
                lst = tt[list_key]
                if not isinstance(lst, list) or not all(isinstance(x, str) and x.strip() for x in lst):
                    raise AutopilotConfigError(
                        f"autopilot config {path}: 'telemetry_triage.{list_key}' must be a list of non-empty strings"
                    )
    if "self_apply" in data:
        sa = data["self_apply"]
        if "max_parallel" in sa:
            mp = sa["max_parallel"]
            if isinstance(mp, bool) or not isinstance(mp, int) or mp < 1 or mp > 8:
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'self_apply.max_parallel' must be an integer in [1, 8]"
                )
        for bool_key in ("use_pueue", "qos"):
            if bool_key in sa and not isinstance(sa[bool_key], bool):
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'self_apply.{bool_key}' must be bool"
                )
    if "batched_full_suite" in data:
        bfs = data["batched_full_suite"]
        if "enabled" in bfs and not isinstance(bfs["enabled"], bool):
            raise AutopilotConfigError(
                f"autopilot config {path}: 'batched_full_suite.enabled' must be bool"
            )
        if "interval_s" in bfs:
            iv = bfs["interval_s"]
            if isinstance(iv, bool) or not isinstance(iv, (int, float)) or not math.isfinite(iv) or iv < 0:
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'batched_full_suite.interval_s' must be a finite non-negative number"
                )
    if "bot" in data:
        bot = data["bot"]
        if "enabled" in bot and bot["enabled"] is not None and not isinstance(bot["enabled"], bool):
            raise AutopilotConfigError(f"autopilot config {path}: 'bot.enabled' must be bool or null")
        if "enabled_hosts" in bot:
            hosts = bot["enabled_hosts"]
            if not isinstance(hosts, list) or not all(
                isinstance(h, str) and bool(normalize_host(h)) for h in hosts
            ):
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'bot.enabled_hosts' must be a list of non-empty hostnames"
                )
    if "weight_budget" in data and data["weight_budget"] is not None:
        wb = data["weight_budget"]
        if isinstance(wb, bool) or not isinstance(wb, int) or wb < 1:
            raise AutopilotConfigError(
                f"autopilot config {path}: 'weight_budget' must be a positive integer or null"
            )
    if "tick_sync_budget_sec" in data and data["tick_sync_budget_sec"] is not None:
        tsb = data["tick_sync_budget_sec"]
        if isinstance(tsb, bool) or not isinstance(tsb, (int, float)) or not math.isfinite(tsb) or tsb < 0:
            raise AutopilotConfigError(
                f"autopilot config {path}: 'tick_sync_budget_sec' must be a finite non-negative number or null"
            )
    if "maintenance" in data:
        mt = data["maintenance"]
        for bool_key in ("enabled", "yield_when_busy", "auto_apply_tier1"):
            if bool_key in mt and not isinstance(mt[bool_key], bool):
                raise AutopilotConfigError(
                    f"autopilot config {path}: 'maintenance.{bool_key}' must be bool"
                )
        for int_key, min_val in (("digest_cap", 1), ("max_per_tick", 0)):
            if int_key in mt:
                val = mt[int_key]
                if isinstance(val, bool) or not isinstance(val, int) or val < min_val:
                    raise AutopilotConfigError(
                        f"autopilot config {path}: 'maintenance.{int_key}' must be an integer >= {min_val}"
                    )
    return _apply_tuner_overlay(DEFAULTS, tuner_ov, data)


def normalize_host(name: str | None) -> str:
    """Normalize a hostname for case-insensitive matching (strips whitespace, trailing dots and `.local`)."""
    raw = str(name or "").strip().rstrip(".").lower()
    if raw.endswith(".local"):
        raw = raw[: -len(".local")]
    return raw.rstrip(".")


def current_host() -> str:
    """Return the normalized local hostname (`$LOOME_HOST`, else `socket.gethostname()`, else `platform.node()`)."""
    raw = os.environ.get("LOOME_HOST", "").strip() or socket.gethostname() or platform.node()
    return normalize_host(raw)


def bot_status(
    cfg_or_state_root: dict[str, Any] | Path | str,
    *,
    hostname: str | None = None,
) -> dict[str, Any]:
    """Evaluate whether the channel bot is enabled on `hostname` (default: local host).

    Rules (fail-closed to prevent dual-host stream contention):
    - An explicit `bot.enabled: false` always disables the bot (kill switch), even if the
      current host appears in `bot.enabled_hosts`.
    - Otherwise, if `bot.enabled_hosts` is non-empty, the bot is enabled ONLY when the
      normalized host appears in `bot.enabled_hosts`.
    - Otherwise, the bot follows `bot.enabled` (disabled by default when unset/`None`).
    """
    host = normalize_host(hostname) if hostname is not None else current_host()
    if isinstance(cfg_or_state_root, dict):
        cfg = cfg_or_state_root
    else:
        cfg = load(cfg_or_state_root)
    if "bot" in cfg and not isinstance(cfg["bot"], dict):
        return {
            "enabled": False,
            "host": host,
            "configured_enabled": False,
            "enabled_hosts": [],
            "reason": "invalid_config: 'bot' must be a dict",
        }
    bot_cfg = cfg.get("bot") or {}
    if "enabled" in bot_cfg and bot_cfg["enabled"] is not None and not isinstance(bot_cfg["enabled"], bool):
        return {
            "enabled": False,
            "host": host,
            "configured_enabled": False,
            "enabled_hosts": [],
            "reason": "invalid_config: 'bot.enabled' must be bool",
        }
    raw_enabled = bot_cfg.get("enabled")
    configured_enabled = bool(raw_enabled) if raw_enabled is not None else False
    if "enabled_hosts" in bot_cfg and not isinstance(bot_cfg["enabled_hosts"], list):
        return {
            "enabled": False,
            "host": host,
            "configured_enabled": configured_enabled,
            "enabled_hosts": [],
            "reason": "invalid_config: 'bot.enabled_hosts' must be a list",
        }
    raw_hosts = bot_cfg.get("enabled_hosts")
    hosts: list[str] = []
    for entry in raw_hosts or []:
        norm = normalize_host(entry) if isinstance(entry, str) else ""
        if not norm:
            return {
                "enabled": False,
                "host": host,
                "configured_enabled": configured_enabled,
                "enabled_hosts": [],
                "reason": "invalid_config: 'bot.enabled_hosts' contains an invalid hostname",
            }
        hosts.append(norm)
    if raw_enabled is False:
        enabled = False
        reason = "disabled_by_config"
    elif hosts:
        if host and host in hosts:
            enabled = True
            reason = "enabled_by_host_allowlist"
        else:
            enabled = False
            reason = "disabled_host_not_allowed"
    elif configured_enabled:
        enabled = True
        reason = "enabled_by_config"
    else:
        enabled = False
        reason = "disabled_by_default"
    return {
        "enabled": enabled,
        "host": host,
        "configured_enabled": configured_enabled,
        "enabled_hosts": hosts,
        "reason": reason,
    }


def is_bot_enabled(
    cfg_or_state_root: dict[str, Any] | Path | str,
    *,
    hostname: str | None = None,
) -> bool:
    """Return True if the channel bot is enabled on `hostname` (default: local host)."""
    return bool(bot_status(cfg_or_state_root, hostname=hostname)["enabled"])
