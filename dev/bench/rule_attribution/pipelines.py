"""Competing Track B (B1) prompt-rule attribution pipelines behind a shared interface.

Variants (RFC §10.2 B1 / D11 BG-1):
  - V1_fp_zscore: Exact fingerprint rate delta + two-proportion z-score.
  - V2_did_shadow_canary: Matched-repo difference-in-differences (DID) +
    14-30d shadow_demoted canary rebound detection + citation/override check.
  - V3_replay_hybrid_judge: Offline dev/bench/ historical replay ablation
    (rule-on vs. rule-off arms) + calibrated hybrid rubric judge, falling back
    to conservative DID/canary when replay data is absent.

Pure Python standard library; zero hardcoded natural-language copy lists (SD-4).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Callable

VERDICTS = ("keep", "probation", "shadow_demote", "retire", "hold_insufficient_data")
EVICTION_VERDICTS = frozenset(("probation", "shadow_demote", "retire"))
DEAD_OR_NOISY_VERDICTS = frozenset(("probation", "shadow_demote", "retire"))

MIN_SESSIONS = 30
SHADOW_MIN_DAYS = 14
SHADOW_MAX_DAYS = 30
QUIET_SHADOW_DAYS = 30
Z_SIGNIFICANT = 1.645  # one-sided alpha = 0.05
REBOUND_Z_THRESHOLD = 1.645
OVERRIDE_MIN_COUNT = 2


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


def _did_z(
    t_pre_k: int,
    t_pre_n: int,
    t_post_k: int,
    t_post_n: int,
    c_pre_k: int,
    c_pre_n: int,
    c_post_k: int,
    c_post_n: int,
) -> tuple[float, float]:
    """Matched-repo difference-in-differences: `(post_t - pre_t) - (post_c - pre_c)`."""
    if min(t_pre_n, t_post_n, c_pre_n, c_post_n) <= 0:
        return 0.0, 0.0
    pt1, pt2 = t_pre_k / t_pre_n, t_post_k / t_post_n
    pc1, pc2 = c_pre_k / c_pre_n, c_post_k / c_post_n
    did = (pt2 - pt1) - (pc2 - pc1)
    var = (
        pt1 * (1.0 - pt1) / t_pre_n
        + pt2 * (1.0 - pt2) / t_post_n
        + pc1 * (1.0 - pc1) / c_pre_n
        + pc2 * (1.0 - pc2) / c_post_n
    )
    se = math.sqrt(max(var, 0.0))
    if se == 0.0:
        return did, 0.0
    return did, did / se


def _shadow_rebound_z(shadow_events: int, shadow_sessions: int, baseline_rate: float) -> tuple[float, float]:
    """One-sample z-test comparing shadow-window rate against baseline rate."""
    if shadow_sessions <= 0:
        return 0.0, 0.0
    p_shadow = shadow_events / shadow_sessions
    p0 = max(baseline_rate, 0.005)
    se = math.sqrt(p0 * (1.0 - p0) / shadow_sessions)
    if se == 0.0:
        return p_shadow - baseline_rate, 0.0
    return p_shadow - baseline_rate, (p_shadow - baseline_rate) / se


def _byte_value_density(citations: int, overrides: int, effect_bonus: float, chars: int) -> float:
    raw = max(0.0, (citations - overrides) + effect_bonus)
    return raw / max(chars, 1)


def v1_fp_zscore(case: dict) -> AttributionResult:
    """V1: Exact fingerprint rate delta + time-window z-score (no control, no canary, no replay)."""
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

    # Naive z-score attribution: credits any raw drop as effective, flags any flat/positive rate as probation.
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


def v2_did_shadow_canary(case: dict) -> AttributionResult:
    """V2: Matched-repo DID + 14-30d shadow_demoted canary + citations/overrides + budget density."""
    sig = case["origin_signal"]
    t_pre_k, t_pre_n = int(sig["pre_events"]), int(sig["pre_sessions"])
    t_post_k, t_post_n = int(sig["post_events"]), int(sig["post_sessions"])
    c_pre_k, c_pre_n = int(sig["control_pre_events"]), int(sig["control_pre_sessions"])
    c_post_k, c_post_n = int(sig["control_post_events"]), int(sig["control_post_sessions"])
    citations = int(case.get("citations", 0))
    overrides = int(case.get("overrides", 0))
    unused_days = int(case.get("unused_days", 0))
    chars = int(case.get("chars", 0))
    budget_pressure = bool(case.get("budget_pressure", False))
    shadow = case.get("shadow_canary")
    status = case.get("current_status", "active")

    # Signal 3: Shadow-demotion canary (fast safety rollback before window completes).
    if status == "shadow_demoted" and isinstance(shadow, dict):
        w_days = int(shadow.get("window_days", 0))
        base_rate = float(shadow.get("baseline_rate", 0.0))
        s_events = int(shadow.get("shadow_events", 0))
        s_sessions = int(shadow.get("shadow_sessions", 0))
        r_delta, r_z = _shadow_rebound_z(s_events, s_sessions, base_rate)

        if s_events > 0 and r_z >= REBOUND_Z_THRESHOLD:
            return AttributionResult(
                verdict="keep",
                reason=f"origin signal rebounded during shadow canary (day {w_days}, z={r_z:.2f})",
                time_to_verdict_days=float(w_days),
                compute_cost_units=2.0,
                signals={"shadow_days": w_days, "rebound_delta": round(r_delta, 4), "rebound_z": round(r_z, 3)},
            )
        if w_days < SHADOW_MIN_DAYS:
            return AttributionResult(
                verdict="hold_insufficient_data",
                reason=f"shadow canary in progress ({w_days}/{SHADOW_MIN_DAYS}d)",
                time_to_verdict_days=float(SHADOW_MIN_DAYS),
                compute_cost_units=2.0,
                signals={"shadow_days": w_days, "rebound_z": round(r_z, 3)},
            )
        if s_events == 0 or r_z < 1.0:
            return AttributionResult(
                verdict="retire",
                reason=f"no origin-signal rebound after {w_days}d shadow canary (requires user --confirm)",
                time_to_verdict_days=float(min(w_days, SHADOW_MAX_DAYS)),
                compute_cost_units=2.0,
                signals={"shadow_days": w_days, "shadow_events": s_events, "rebound_z": round(r_z, 3)},
            )

    if t_post_n < MIN_SESSIONS or t_pre_n < MIN_SESSIONS:
        return AttributionResult(
            verdict="hold_insufficient_data",
            reason="insufficient post-activation sessions for DID evaluation",
            time_to_verdict_days=14.0,
            compute_cost_units=2.0,
            signals={"pre_n": t_pre_n, "post_n": t_post_n},
        )

    did, z_did = _did_z(t_pre_k, t_pre_n, t_post_k, t_post_n, c_pre_k, c_pre_n, c_post_k, c_post_n)
    density = _byte_value_density(citations, overrides, max(0.0, -did * 50.0), chars)

    # Signal 2: Explicit citations vs user overrides.
    if overrides >= OVERRIDE_MIN_COUNT and overrides > citations:
        return AttributionResult(
            verdict="probation",
            reason="repeated user overrides exceed explicit citations",
            time_to_verdict_days=14.0,
            compute_cost_units=2.0,
            signals={"did": round(did, 4), "z_did": round(z_did, 3), "overrides": overrides, "citations": citations},
        )

    # Signal 1: Causal matched-repo DID.
    if z_did <= -Z_SIGNIFICANT:
        return AttributionResult(
            verdict="keep",
            reason="matched-repo DID shows statistically significant suppression",
            time_to_verdict_days=14.0,
            compute_cost_units=2.0,
            signals={"did": round(did, 4), "z_did": round(z_did, 3), "byte_value_density": round(density, 6)},
        )

    if z_did >= Z_SIGNIFICANT:
        return AttributionResult(
            verdict="probation",
            reason="matched-repo DID shows worsening recurrence relative to control",
            time_to_verdict_days=14.0,
            compute_cost_units=2.0,
            signals={"did": round(did, 4), "z_did": round(z_did, 3)},
        )

    # Signal 4 & quiet-rule shadow demotion: when DID shows no causal effect, demote long-quiet rules
    # (or low-density verbose rules under budget pressure) into the reversible 14-30d shadow canary.
    t_post_rate = t_post_k / t_post_n
    c_post_rate = c_post_k / c_post_n if c_post_n > 0 else 0.0
    if (
        unused_days >= QUIET_SHADOW_DAYS
        and citations == 0
        and t_post_rate <= 0.06
        and abs(t_post_rate - c_post_rate) <= 0.02
    ):
        return AttributionResult(
            verdict="shadow_demote",
            reason="no causal DID effect and long-quiet with zero citations; enter 14-30d shadow canary",
            time_to_verdict_days=float(unused_days),
            compute_cost_units=2.0,
            signals={
                "did": round(did, 4),
                "z_did": round(z_did, 3),
                "unused_days": unused_days,
                "byte_value_density": round(density, 6),
                "budget_pressure": budget_pressure,
            },
        )

    if (
        budget_pressure
        and citations == 0
        and unused_days >= QUIET_SHADOW_DAYS
        and density < 0.002
    ):
        return AttributionResult(
            verdict="shadow_demote",
            reason="low byte-value density under >=80% context budget pressure",
            time_to_verdict_days=float(unused_days),
            compute_cost_units=2.0,
            signals={"did": round(did, 4), "z_did": round(z_did, 3), "byte_value_density": round(density, 6)},
        )

    # Active high-volume rule with zero suppression relative to control -> probation (upgrade to guard).
    if t_pre_k >= 10 and t_post_k >= 10 and abs(did) <= 0.03 and citations <= 1:
        return AttributionResult(
            verdict="probation",
            reason="persistent origin-signal recurrence with zero causal suppression",
            time_to_verdict_days=14.0,
            compute_cost_units=2.0,
            signals={"did": round(did, 4), "z_did": round(z_did, 3)},
        )

    return AttributionResult(
        verdict="hold_insufficient_data",
        reason="DID within noise band and canary/budget triggers not met",
        time_to_verdict_days=14.0,
        compute_cost_units=2.0,
        signals={"did": round(did, 4), "z_did": round(z_did, 3)},
    )


def v3_replay_hybrid_judge(case: dict) -> AttributionResult:
    """V3: Offline dev/bench/ replay ablation + calibrated hybrid rubric judge.

    Falls back conservatively to V2 DID/canary when replay data is absent.
    """
    replay = case.get("replay_ablation")
    if not isinstance(replay, dict):
        fallback = v2_did_shadow_canary(case)
        return AttributionResult(
            verdict=fallback.verdict,
            reason=f"no replay data; fallback V2: {fallback.reason}",
            time_to_verdict_days=fallback.time_to_verdict_days,
            compute_cost_units=fallback.compute_cost_units,
            signals={**fallback.signals, "used_replay": False},
        )

    tasks_total = int(replay.get("tasks_total", 0))
    on_pass = int(replay.get("rule_on_pass", 0))
    off_pass = int(replay.get("rule_off_pass", 0))
    sr_caught = int(replay.get("seeded_regressions_caught", 0))
    sr_total = int(replay.get("seeded_regressions_total", 0))
    scores_on = [float(x) for x in replay.get("judge_scores_on", ())]
    scores_off = [float(x) for x in replay.get("judge_scores_off", ())]
    calibrated = bool(replay.get("judge_calibrated", False))
    citations = int(case.get("citations", 0))
    overrides = int(case.get("overrides", 0))
    status = case.get("current_status", "active")
    shadow = case.get("shadow_canary")
    unused_days = int(case.get("unused_days", 0))

    # Deterministic hard gate: any seeded regression caught under rule-off -> keep.
    if sr_total > 0 and sr_caught > 0:
        return AttributionResult(
            verdict="keep",
            reason=f"offline replay caught {sr_caught}/{sr_total} seeded regression(s) under rule-off",
            time_to_verdict_days=1.0,
            compute_cost_units=12.0,
            signals={"used_replay": True, "seeded_caught": sr_caught, "seeded_total": sr_total},
        )

    pass_delta = (on_pass - off_pass) / tasks_total if tasks_total > 0 else 0.0
    mean_on = sum(scores_on) / len(scores_on) if scores_on else 0.0
    mean_off = sum(scores_off) / len(scores_off) if scores_off else 0.0
    judge_delta = mean_on - mean_off if (calibrated and scores_on and scores_off) else 0.0

    # Clear positive causal value on replay ablation + calibrated judge.
    if pass_delta >= 0.15 or (calibrated and judge_delta >= 0.12):
        return AttributionResult(
            verdict="keep",
            reason=f"replay ablation shows protective lift (pass_delta={pass_delta:+.2f}, judge_delta={judge_delta:+.2f})",
            time_to_verdict_days=1.0,
            compute_cost_units=12.0,
            signals={
                "used_replay": True,
                "pass_delta": round(pass_delta, 4),
                "judge_delta": round(judge_delta, 4),
            },
        )

    # Override dominance or harmful/negative replay delta -> probation.
    if (overrides >= OVERRIDE_MIN_COUNT and overrides > citations) or pass_delta < -0.02 or judge_delta < -0.02:
        return AttributionResult(
            verdict="probation",
            reason="replay shows zero/negative lift or user overrides dominate",
            time_to_verdict_days=1.0,
            compute_cost_units=12.0,
            signals={
                "used_replay": True,
                "pass_delta": round(pass_delta, 4),
                "judge_delta": round(judge_delta, 4),
                "overrides": overrides,
            },
        )

    # Zero replay lift + shadow canary complete -> retire (requires user --confirm).
    if status == "shadow_demoted" and isinstance(shadow, dict):
        w_days = int(shadow.get("window_days", 0))
        s_events = int(shadow.get("shadow_events", 0))
        if w_days >= SHADOW_MIN_DAYS and s_events == 0 and abs(pass_delta) <= 0.02:
            return AttributionResult(
                verdict="retire",
                reason=f"zero replay lift and zero rebound in {w_days}d shadow canary (requires user --confirm)",
                time_to_verdict_days=float(w_days),
                compute_cost_units=12.0,
                signals={"used_replay": True, "pass_delta": round(pass_delta, 4), "shadow_days": w_days},
            )

    # Zero replay lift on active rule: long-quiet -> shadow_demote; noisy recurrence -> probation.
    if abs(pass_delta) <= 0.02 and abs(judge_delta) <= 0.02:
        if unused_days >= QUIET_SHADOW_DAYS and citations == 0:
            return AttributionResult(
                verdict="shadow_demote",
                reason="zero replay lift and long-quiet with zero citations",
                time_to_verdict_days=1.0,
                compute_cost_units=12.0,
                signals={"used_replay": True, "pass_delta": round(pass_delta, 4), "judge_delta": round(judge_delta, 4)},
            )
        return AttributionResult(
            verdict="probation",
            reason="zero replay lift on active rule; candidate to upgrade to deterministic guard",
            time_to_verdict_days=1.0,
            compute_cost_units=12.0,
            signals={"used_replay": True, "pass_delta": round(pass_delta, 4), "judge_delta": round(judge_delta, 4)},
        )

    return AttributionResult(
        verdict="hold_insufficient_data",
        reason="ambiguous replay ablation",
        time_to_verdict_days=1.0,
        compute_cost_units=12.0,
        signals={"used_replay": True, "pass_delta": round(pass_delta, 4), "judge_delta": round(judge_delta, 4)},
    )


PIPELINES: dict[str, Callable[[dict], AttributionResult]] = {
    "V1_fp_zscore": v1_fp_zscore,
    "V2_did_shadow_canary": v2_did_shadow_canary,
    "V3_replay_hybrid_judge": v3_replay_hybrid_judge,
}
