"""Competing Track B (B1) prompt-rule attribution pipelines behind a shared interface.

Single source of truth (CS-1 / SC-9):
  - `V1_fp_zscore`: Baseline exact fingerprint rate delta + two-proportion z-score
    (benchmark-only comparison arm).
  - `V2_did_shadow_canary`: Thin wrapper around shipped `core/delivery-workflow/assets.py`
    (`evaluate_rule_signals(..., mode="v2")`).
  - `V3_replay_hybrid_judge`: Thin wrapper around shipped `core/delivery-workflow/assets.py`
    (`evaluate_rule_signals(..., mode="v3")`).

Pure Python standard library; zero hardcoded natural-language copy lists (SD-4).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
import sys
from typing import Callable

_DELIVERY_DIR = Path(__file__).resolve().parents[3] / "core" / "delivery-workflow"
if str(_DELIVERY_DIR) not in sys.path:
    sys.path.insert(0, str(_DELIVERY_DIR))

import assets as assets_mod  # noqa: E402

VERDICTS = ("keep", "probation", "shadow_demote", "retire", "hold_insufficient_data")
EVICTION_VERDICTS = frozenset(("probation", "shadow_demote", "retire"))
DEAD_OR_NOISY_VERDICTS = frozenset(("probation", "shadow_demote", "retire"))

MIN_SESSIONS = assets_mod.RULE_MIN_SESSIONS
SHADOW_MIN_DAYS = assets_mod.DEFAULT_SHADOW_MIN_DAYS
SHADOW_MAX_DAYS = assets_mod.DEFAULT_SHADOW_MAX_DAYS
QUIET_SHADOW_DAYS = assets_mod.DEFAULT_QUIET_DAYS
Z_SIGNIFICANT = assets_mod.RULE_Z_SIGNIFICANT
OVERRIDE_MIN_COUNT = assets_mod.RULE_OVERRIDE_MIN_COUNT

_ACTION_TO_VERDICT = {
    "keep": "keep",
    "restore_active": "keep",
    "probation": "probation",
    "shadow_demote": "shadow_demote",
    "propose_retire": "retire",
    "hold_shadow": "hold_insufficient_data",
    "hold_insufficient_data": "hold_insufficient_data",
    "none": "hold_insufficient_data",
}


@dataclass(frozen=True)
class AttributionResult:
    verdict: str
    reason: str
    time_to_verdict_days: float
    compute_cost_units: float
    signals: dict = field(default_factory=dict)


def _two_prop_z(k1: int, n1: int, k2: int, n2: int) -> tuple[float, float]:
    """Return `(rate_delta = p2 - p1, z_score)` for two binomial proportions."""
    if n1 <= 0 or n2 <= 0:
        return 0.0, 0.0
    p1 = k1 / n1
    p2 = k2 / n2
    delta = p2 - p1
    pooled = (k1 + k2) / (n1 + n2)
    se = math.sqrt(max(pooled * (1.0 - pooled) * (1.0 / n1 + 1.0 / n2), 0.0))
    if se == 0.0:
        return delta, 0.0
    return delta, delta / se


def v1_fp_zscore(case: dict) -> AttributionResult:
    """V1 baseline: Exact fingerprint rate delta + time-window z-score (no control, no canary, no replay)."""
    sig = case["origin_signal"]
    pre_k, pre_n = int(sig["pre_events"]), int(sig["pre_sessions"])
    post_k, post_n = int(sig["post_events"]), int(sig["post_sessions"])
    citations = int(case.get("citations", 0))
    overrides = int(case.get("overrides", 0))
    unused_days = int(case.get("unused_days", 0))

    if post_n < MIN_SESSIONS or pre_n < MIN_SESSIONS:
        return AttributionResult(
            verdict="hold_insufficient_data",
            reason="insufficient sessions for z-score window",
            time_to_verdict_days=14.0,
            compute_cost_units=1.0,
            signals={"pre_n": pre_n, "post_n": post_n},
        )

    delta, z = _two_prop_z(pre_k, pre_n, post_k, post_n)

    if overrides >= OVERRIDE_MIN_COUNT and overrides > citations:
        return AttributionResult(
            verdict="probation",
            reason="repeated user overrides exceed citations",
            time_to_verdict_days=14.0,
            compute_cost_units=1.0,
            signals={"rate_delta": round(delta, 4), "z": round(z, 3), "overrides": overrides},
        )

    if z <= -Z_SIGNIFICANT:
        return AttributionResult(
            verdict="keep",
            reason="raw fingerprint rate dropped significantly",
            time_to_verdict_days=14.0,
            compute_cost_units=1.0,
            signals={"rate_delta": round(delta, 4), "z": round(z, 3)},
        )

    if z >= 0.5 and citations <= 2:
        return AttributionResult(
            verdict="probation",
            reason="raw fingerprint rate did not drop",
            time_to_verdict_days=14.0,
            compute_cost_units=1.0,
            signals={"rate_delta": round(delta, 4), "z": round(z, 3)},
        )

    if unused_days >= QUIET_SHADOW_DAYS and citations == 0:
        return AttributionResult(
            verdict="shadow_demote",
            reason="unused >= quiet threshold with zero citations",
            time_to_verdict_days=float(unused_days),
            compute_cost_units=1.0,
            signals={"rate_delta": round(delta, 4), "z": round(z, 3), "unused_days": unused_days},
        )

    if abs(delta) <= 0.015 and citations == 0 and pre_k >= 8:
        return AttributionResult(
            verdict="probation",
            reason="flat recurrence with zero citations",
            time_to_verdict_days=14.0,
            compute_cost_units=1.0,
            signals={"rate_delta": round(delta, 4), "z": round(z, 3)},
        )

    return AttributionResult(
        verdict="hold_insufficient_data",
        reason="rate delta within noise band",
        time_to_verdict_days=14.0,
        compute_cost_units=1.0,
        signals={"rate_delta": round(delta, 4), "z": round(z, 3)},
    )


def _case_to_assets_args(case: dict) -> tuple[dict, dict]:
    rec = {
        "asset_id": case["rule_id"],
        "path_or_ref": f"rules/{case['rule_id']}.md",
        "status": case.get("current_status", "active"),
    }
    metrics = {
        "citations": case.get("citations", 0),
        "overrides": case.get("overrides", 0),
        "unused_days": case.get("unused_days", 0),
        "chars": case.get("chars", 0),
        "estimated_tokens": case.get("estimated_tokens", 0),
        "origin_signal": case.get("origin_signal"),
        "shadow_canary": case.get("shadow_canary"),
        "replay_ablation": case.get("replay_ablation"),
    }
    return rec, metrics


def _estimate_time_days(ev: dict, case: dict) -> float:
    sr = ev.get("signals", {}).get("shadow_canary_or_replay", {})
    if ev.get("pipeline") == "V3_replay_hybrid_judge":
        if "window_days" in sr:
            return float(min(int(sr["window_days"]), SHADOW_MAX_DAYS))
        return 1.0
    if "window_days" in sr:
        w = int(sr["window_days"])
        if ev.get("action") == "hold_shadow":
            return float(SHADOW_MIN_DAYS)
        return float(min(w, SHADOW_MAX_DAYS))
    if ev.get("action") == "shadow_demote":
        return float(case.get("unused_days", QUIET_SHADOW_DAYS))
    return 14.0


def _wrap_assets_eval(case: dict, *, mode: str) -> AttributionResult:
    rec, metrics = _case_to_assets_args(case)
    ev = assets_mod.evaluate_rule_signals(
        rec,
        metrics,
        budget_pressure=bool(case.get("budget_pressure", False)),
        chars=int(case.get("chars", 0)),
        estimated_tokens=int(case.get("estimated_tokens", 0)),
        shadow_min_days=SHADOW_MIN_DAYS,
        shadow_max_days=SHADOW_MAX_DAYS,
        quiet_days=QUIET_SHADOW_DAYS,
        mode=mode,
    )
    verdict = _ACTION_TO_VERDICT[ev["action"]]
    cost = 12.0 if ev["pipeline"] == "V3_replay_hybrid_judge" else 2.0
    return AttributionResult(
        verdict=verdict,
        reason=ev["reason"],
        time_to_verdict_days=_estimate_time_days(ev, case),
        compute_cost_units=cost,
        signals=ev["signals"],
    )


def v2_did_shadow_canary(case: dict) -> AttributionResult:
    """V2: Calls shipped assets.evaluate_rule_signals(..., mode='v2')."""
    return _wrap_assets_eval(case, mode="v2")


def v3_replay_hybrid_judge(case: dict) -> AttributionResult:
    """V3: Calls shipped assets.evaluate_rule_signals(..., mode='v3')."""
    return _wrap_assets_eval(case, mode="v3")


PIPELINES: dict[str, Callable[[dict], AttributionResult]] = {
    "V1_fp_zscore": v1_fp_zscore,
    "V2_did_shadow_canary": v2_did_shadow_canary,
    "V3_replay_hybrid_judge": v3_replay_hybrid_judge,
}
