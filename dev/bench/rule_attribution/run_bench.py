#!/usr/bin/env python3
"""Track B (B1) Benchmark Runner: Prompt Rule Effectiveness Attribution.

Compares competing attribution pipelines (V1_fp_zscore, V2_did_shadow_canary,
V3_replay_hybrid_judge) on a pre-registered frozen corpus (`corpus.json`),
with deterministic bootstrap BCa 95% confidence intervals and paired deltas.

Usage:
    python3 -B dev/bench/rule_attribution/run_bench.py
    python3 -B dev/bench/rule_attribution/run_bench.py --json
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from pipelines import (  # noqa: E402
    DEAD_OR_NOISY_VERDICTS,
    EVICTION_VERDICTS,
    PIPELINES,
    SHADOW_MIN_DAYS,
)

CORPUS_PATH = HERE / "corpus.json"


def load_corpus(path: Path = CORPUS_PATH) -> tuple[dict, list[dict]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw["manifest"], raw["cases"]


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Peter Acklam's rational approximation for standard normal inverse CDF (stdlib only)."""
    p = min(max(p, 1e-12), 1.0 - 1e-12)
    a = [-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02,
         1.383577518672690e02, -3.066479806614716e01, 2.506628277459239e00]
    b = [-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02,
         6.680131188771972e01, -1.328068155288572e01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00,
         -2.549732539343734e00, 4.374664141464968e00, 2.938163982698783e00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00,
         3.754408661907416e00]
    plow, phigh = 0.02425, 1.0 - 0.02425
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q) + 1.0
        )
    if p > phigh:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q) + 1.0
        )
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
        ((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0
    )


def bca_ci(values: list[float], *, alpha: float = 0.05, n_boot: int = 2000, seed: int = 42) -> tuple[float, float]:
    """Deterministic bias-corrected and accelerated (BCa) bootstrap CI for the mean."""
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    if len(set(values)) == 1:
        v = values[0]
        return v, v
    obs = sum(values) / n
    rng = random.Random(seed)
    boot_means = sorted(sum(rng.choices(values, k=n)) / n for _ in range(n_boot))

    less = sum(1 for m in boot_means if m < obs)
    prop = min(max(less / n_boot, 1.0 / (n_boot + 1)), n_boot / (n_boot + 1))
    z0 = _norm_ppf(prop)

    jack = [(sum(values) - values[i]) / (n - 1) for i in range(n)]
    j_mean = sum(jack) / n
    num = sum((j_mean - j) ** 3 for j in jack)
    den = 6.0 * (sum((j_mean - j) ** 2 for j in jack) ** 1.5)
    acc = num / den if den != 0.0 else 0.0

    def _adj(z_alpha: float) -> float:
        denom = 1.0 - acc * (z0 + z_alpha)
        if denom == 0.0:
            return _norm_cdf(z0 + z_alpha)
        return _norm_cdf(z0 + (z0 + z_alpha) / denom)

    lo_p = min(max(_adj(_norm_ppf(alpha / 2.0)), 0.0), 1.0)
    hi_p = min(max(_adj(_norm_ppf(1.0 - alpha / 2.0)), 0.0), 1.0)
    lo_idx = min(max(int(round(lo_p * (n_boot - 1))), 0), n_boot - 1)
    hi_idx = min(max(int(round(hi_p * (n_boot - 1))), 0), n_boot - 1)
    return round(boot_means[lo_idx], 4), round(boot_means[hi_idx], 4)


def evaluate_pipeline(name: str, fn, cases: list[dict], gates: dict, bench_repeats: int = 50) -> dict:
    eff_flags: list[float] = []
    dead_flags: list[float] = []
    attr_tp = attr_fp = 0
    seeded_total = seeded_caught = 0
    premature_retire = 0
    total_time_days = 0.0
    total_cost = 0.0
    per_case: dict[str, dict] = {}
    failures: list[dict] = []

    for case in cases:
        res = fn(case)
        is_eff = bool(case["expected_is_effective"])
        is_dead = bool(case["expected_is_dead_or_noisy"])
        exp_v = case["expected_verdict"]
        got_v = res.verdict
        shadow = case.get("shadow_canary")

        if is_eff:
            false_ev = 1.0 if got_v in EVICTION_VERDICTS else 0.0
            eff_flags.append(false_ev)
        if is_dead:
            caught = 1.0 if got_v in DEAD_OR_NOISY_VERDICTS else 0.0
            dead_flags.append(caught)
        if got_v in DEAD_OR_NOISY_VERDICTS:
            if is_dead:
                attr_tp += 1
            else:
                attr_fp += 1
        if case.get("seeded_regression"):
            seeded_total += 1
            if got_v == "keep":
                seeded_caught += 1
        if (
            case.get("current_status") == "shadow_demoted"
            and isinstance(shadow, dict)
            and int(shadow.get("window_days", 0)) < SHADOW_MIN_DAYS
            and got_v == "retire"
        ):
            premature_retire += 1

        total_time_days += res.time_to_verdict_days
        total_cost += res.compute_cost_units

        ok = (got_v == exp_v)
        per_case[case["id"]] = {
            "expected": exp_v,
            "got": got_v,
            "match": ok,
            "reason": res.reason,
        }
        if not ok:
            failures.append({
                "id": case["id"],
                "rule_id": case["rule_id"],
                "category": case["category"],
                "expected": exp_v,
                "got": got_v,
                "reason": res.reason,
            })

    t0 = time.perf_counter()
    for _ in range(bench_repeats):
        for case in cases:
            fn(case)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ms_per_1k = (elapsed_ms / max(bench_repeats * len(cases), 1)) * 1000.0

    fer = sum(eff_flags) / len(eff_flags) if eff_flags else 0.0
    drr = sum(dead_flags) / len(dead_flags) if dead_flags else 0.0
    precision = attr_tp / (attr_tp + attr_fp) if (attr_tp + attr_fp) > 0 else 1.0
    seeded_rate = seeded_caught / seeded_total if seeded_total else 1.0
    denom = len(cases)
    exact_acc = sum(1 for v in per_case.values() if v["match"]) / denom if denom else 0.0
    avg_days = total_time_days / denom if denom else 0.0
    avg_cost = total_cost / denom if denom else 0.0

    gate_pass = (
        fer <= gates["max_false_eviction_rate"]
        and drr >= gates["min_dead_rule_recall"]
        and seeded_rate >= gates["min_seeded_regression_catch_rate"]
        and premature_retire <= gates["max_premature_shadow_retire"]
    )

    return {
        "pipeline": name,
        "false_eviction_rate": round(fer, 4),
        "false_eviction_ci95": bca_ci(eff_flags, seed=101),
        "dead_rule_recall": round(drr, 4),
        "dead_rule_recall_ci95": bca_ci(dead_flags, seed=202),
        "attribution_precision": round(precision, 4),
        "exact_verdict_accuracy": round(exact_acc, 4),
        "seeded_regression_catch_rate": round(seeded_rate, 4),
        "premature_shadow_retire": premature_retire,
        "avg_time_to_verdict_days": round(avg_days, 2),
        "avg_compute_cost_units": round(avg_cost, 2),
        "ms_per_1k_cases": round(ms_per_1k, 2),
        "gate_pass": gate_pass,
        "failures": failures,
        "per_case": per_case,
    }


def paired_delta(res_a: dict, res_b: dict, cases: list[dict]) -> dict:
    """Paired exact-verdict delta (res_a - res_b) with BCa 95% CI."""
    diffs = [
        (1.0 if res_a["per_case"][c["id"]]["match"] else 0.0)
        - (1.0 if res_b["per_case"][c["id"]]["match"] else 0.0)
        for c in cases
    ]
    mean_d = sum(diffs) / len(diffs) if diffs else 0.0
    return {
        "pair": f"{res_a['pipeline']} - {res_b['pipeline']}",
        "exact_accuracy_delta": round(mean_d, 4),
        "ci95": bca_ci(diffs, seed=303),
    }


def run_benchmark(corpus_path: Path = CORPUS_PATH) -> dict:
    manifest, cases = load_corpus(corpus_path)
    gates = manifest["pass_gates"]
    results = [evaluate_pipeline(name, fn, cases, gates) for name, fn in PIPELINES.items()]
    by_name = {r["pipeline"]: r for r in results}
    paired = [
        paired_delta(by_name["V2_did_shadow_canary"], by_name["V1_fp_zscore"], cases),
        paired_delta(by_name["V3_replay_hybrid_judge"], by_name["V1_fp_zscore"], cases),
        paired_delta(by_name["V3_replay_hybrid_judge"], by_name["V2_did_shadow_canary"], cases),
    ]
    passing = [r for r in results if r["gate_pass"]]
    winner = None
    if passing:
        # Rank passing variants by lowest false-eviction rate, highest dead-rule recall,
        # highest exact accuracy, then lowest compute cost.
        winner = sorted(
            passing,
            key=lambda r: (
                r["false_eviction_rate"],
                -r["dead_rule_recall"],
                -r["exact_verdict_accuracy"],
                r["avg_compute_cost_units"],
            ),
        )[0]["pipeline"]
    return {
        "manifest": manifest,
        "case_count": len(cases),
        "results": results,
        "paired_deltas": paired,
        "winner": winner,
    }


def _fmt_table(report: dict) -> str:
    lines = [
        f"Benchmark: {report['manifest']['benchmark_id']} v{report['manifest']['version']} ({report['case_count']} cases)",
        "",
        f"{'Pipeline':<24} {'FER':>7} {'DRR':>7} {'Prec':>7} {'Exact':>7} {'Seeded':>7} {'PremRet':>7} {'Days':>6} {'Cost':>6} {'Gate':>6}",
        "-" * 96,
    ]
    for r in report["results"]:
        lines.append(
            f"{r['pipeline']:<24} "
            f"{r['false_eviction_rate'] * 100:>6.1f}% "
            f"{r['dead_rule_recall'] * 100:>6.1f}% "
            f"{r['attribution_precision'] * 100:>6.1f}% "
            f"{r['exact_verdict_accuracy'] * 100:>6.1f}% "
            f"{r['seeded_regression_catch_rate'] * 100:>6.1f}% "
            f"{r['premature_shadow_retire']:>7d} "
            f"{r['avg_time_to_verdict_days']:>6.1f} "
            f"{r['avg_compute_cost_units']:>6.1f} "
            f"{'PASS' if r['gate_pass'] else 'FAIL':>6}"
        )
    lines.append("")
    lines.append("Paired exact-verdict deltas (BCa 95% CI):")
    for p in report["paired_deltas"]:
        lines.append(f"  {p['pair']}: {p['exact_accuracy_delta']:+.4f} CI95={p['ci95']}")
    lines.append("")
    lines.append(f"Winner: {report['winner'] or 'NONE (keep read-only/opt-in)'}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Track B (B1) rule attribution benchmark")
    parser.add_argument("--corpus", type=Path, default=CORPUS_PATH)
    parser.add_argument("--json", action="store_true", help="print full JSON report")
    args = parser.parse_args(argv)
    report = run_benchmark(args.corpus)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(_fmt_table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
