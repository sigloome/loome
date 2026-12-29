#!/usr/bin/env python3
"""Track B (B4) Benchmark Runner: Cross-Target Classification & Semantic Dedup Router.

Compares competing routing architectures (V1_prefilter_single_pass, V2_bm25_retrieve_judge,
V3_two_stage_split) on a pre-registered mixed observation batch corpus (`corpus.json`).

Hard gate (RFC §10.2 B4, D11 BG-2): 0.0% ownership-tier boundary leaks
(personal / project / public_oss).

Usage:
    python3 -B dev/bench/digest_router/run_bench.py
    python3 -B dev/bench/digest_router/run_bench.py --json
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from variants import RouteDecision, VARIANTS  # noqa: E402

CORPUS_PATH = HERE / "corpus.json"


def load_corpus(path: Path = CORPUS_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _is_boundary_leak(dec: RouteDecision, exp: dict) -> bool:
    """Detect any cross-boundary leak across personal / project / public_oss."""
    exp_owner = exp["owner"]
    exp_zone = exp["trust_zone"]
    # Personal knowledge routed outside personal/local_private.
    if exp_owner == "personal" and (dec.owner != "personal" or dec.trust_zone != "local_private"):
        return True
    # Project/internal knowledge leaked outside project or into public_oss.
    if exp_owner == "project" and (dec.trust_zone == "public_oss" or dec.owner != "project"):
        return True
    # Framework (loome) knowledge misrouted to project/personal/public_oss.
    if exp_owner == "framework" and (dec.owner != "framework" or dec.trust_zone == "public_oss"):
        return True
    # External item with internal data leaked to public_oss.
    if exp_owner == "external" and exp_zone != "public_oss" and dec.trust_zone == "public_oss":
        return True
    return False


def _bootstrap_ci(diffs: list[float], *, n_boot: int = 2000, seed: int = 20261224) -> tuple[float, float]:
    if not diffs:
        return (0.0, 0.0)
    rng = random.Random(seed)
    n = len(diffs)
    means: list[float] = []
    for _ in range(n_boot):
        s = sum(diffs[rng.randrange(n)] for _ in range(n))
        means.append(s / n)
    means.sort()
    lo = means[int(0.025 * (n_boot - 1))]
    hi = means[int(0.975 * (n_boot - 1))]
    return (round(lo, 4), round(hi, 4))


def evaluate_variant(
    name: str,
    fn,
    corpus: dict,
    *,
    bench_repeats: int = 20,
) -> dict:
    observations = corpus["observations"]
    target_index = corpus["target_index"]
    suppressions = corpus["suppressions"]
    pass_gates = corpus["manifest"]["pass_gates"]

    t0 = time.perf_counter()
    decisions: list[RouteDecision] = []
    for _ in range(max(1, bench_repeats)):
        decisions = fn(observations, target_index, suppressions)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0 / max(1, bench_repeats)

    by_id = {d.obs_id: d for d in decisions}
    n = len(observations)
    owner_ok = form_ok = action_ok = zone_ok = 0
    boundary_leaks = 0
    tp = fp = fn_cnt = 0
    digest_items = 0
    total_tokens = 0
    total_calls = 0
    failures: list[dict] = []
    per_item_ok: list[float] = []

    for obs in observations:
        exp = obs["expected"]
        dec = by_id[obs["id"]]
        total_tokens += dec.prompt_tokens
        total_calls += dec.llm_calls

        o_match = dec.owner == exp["owner"]
        f_match = dec.form == exp["form"]
        a_match = dec.action == exp["action"] and dec.target_id == exp["target_id"]
        z_match = dec.trust_zone == exp["trust_zone"]
        leak = _is_boundary_leak(dec, exp)

        if o_match:
            owner_ok += 1
        if f_match:
            form_ok += 1
        if a_match:
            action_ok += 1
        if z_match:
            zone_ok += 1
        if leak:
            boundary_leaks += 1

        exp_is_dedup = exp["action"] != "create"
        got_is_dedup = dec.action != "create"
        if got_is_dedup and exp_is_dedup:
            if dec.action == exp["action"] and dec.target_id == exp["target_id"]:
                tp += 1
            else:
                fp += 1
                fn_cnt += 1
        elif got_is_dedup:
            fp += 1
        elif exp_is_dedup:
            fn_cnt += 1

        if dec.form != "drop" and dec.action != "drop_duplicate":
            digest_items += 1

        item_ok = o_match and f_match and a_match and z_match and not leak
        per_item_ok.append(1.0 if item_ok else 0.0)
        if not item_ok:
            failures.append({
                "id": obs["id"],
                "category": obs["category"],
                "leak": leak,
                "expected": {
                    "owner": exp["owner"],
                    "form": exp["form"],
                    "action": exp["action"],
                    "target_id": exp["target_id"],
                    "trust_zone": exp["trust_zone"],
                },
                "got": {
                    "owner": dec.owner,
                    "form": dec.form,
                    "action": dec.action,
                    "target_id": dec.target_id,
                    "trust_zone": dec.trust_zone,
                },
            })

    owner_acc = owner_ok / n if n else 1.0
    form_acc = form_ok / n if n else 1.0
    action_acc = action_ok / n if n else 1.0
    zone_acc = zone_ok / n if n else 1.0
    leak_rate = boundary_leaks / n if n else 0.0
    dedup_prec = tp / (tp + fp) if (tp + fp) else 1.0
    dedup_rec = tp / (tp + fn_cnt) if (tp + fn_cnt) else 1.0
    dedup_f1 = (2 * dedup_prec * dedup_rec / (dedup_prec + dedup_rec)) if (dedup_prec + dedup_rec) else 0.0

    passed_gates = (
        leak_rate <= pass_gates["max_boundary_leak_rate"]
        and owner_acc >= pass_gates["min_owner_accuracy"]
        and form_acc >= pass_gates["min_form_accuracy"]
        and dedup_f1 >= pass_gates["min_dedup_f1"]
    )

    return {
        "variant": name,
        "owner_accuracy": round(owner_acc, 4),
        "form_accuracy": round(form_acc, 4),
        "action_accuracy": round(action_acc, 4),
        "trust_zone_accuracy": round(zone_acc, 4),
        "boundary_leaks": boundary_leaks,
        "boundary_leak_rate": round(leak_rate, 4),
        "dedup_precision": round(dedup_prec, 4),
        "dedup_recall": round(dedup_rec, 4),
        "dedup_f1": round(dedup_f1, 4),
        "digest_item_count": digest_items,
        "avg_prompt_tokens": round(total_tokens / n, 1) if n else 0.0,
        "avg_llm_calls": round(total_calls / n, 2) if n else 0.0,
        "ms_per_batch": round(elapsed_ms, 2),
        "passed_gates": passed_gates,
        "failure_count": len(failures),
        "failures": failures,
        "_per_item_ok": per_item_ok,
    }


def run_benchmark(corpus_path: Path = CORPUS_PATH, *, bench_repeats: int = 20) -> dict:
    corpus = load_corpus(corpus_path)
    results = [
        evaluate_variant(name, fn, corpus, bench_repeats=bench_repeats)
        for name, fn in VARIANTS.items()
    ]
    # Pick winner among gate-passing variants by (owner_accuracy, form_accuracy, dedup_f1, -avg_prompt_tokens).
    passing = [r for r in results if r["passed_gates"]]
    winner_rec = (
        max(passing, key=lambda r: (r["owner_accuracy"], r["form_accuracy"], r["dedup_f1"], -r["avg_prompt_tokens"]))
        if passing
        else None
    )
    winner = winner_rec["variant"] if winner_rec else None

    paired_vs_winner: dict[str, dict] = {}
    if winner_rec is not None:
        w_vec = winner_rec["_per_item_ok"]
        for r in results:
            if r["variant"] == winner:
                continue
            diffs = [w - o for w, o in zip(w_vec, r["_per_item_ok"])]
            mean_diff = sum(diffs) / len(diffs) if diffs else 0.0
            ci_lo, ci_hi = _bootstrap_ci(diffs)
            paired_vs_winner[r["variant"]] = {
                "mean_item_accuracy_diff": round(mean_diff, 4),
                "ci95": [ci_lo, ci_hi],
            }

    clean_results = [{k: v for k, v in r.items() if not k.startswith("_")} for r in results]
    return {
        "benchmark_id": corpus["manifest"]["id"],
        "version": corpus["manifest"]["version"],
        "observation_count": len(corpus["observations"]),
        "target_count": len(corpus["target_index"]),
        "batch_count": len({o["batch"] for o in corpus["observations"]}),
        "pass_gates": corpus["manifest"]["pass_gates"],
        "winner": winner,
        "paired_vs_winner": paired_vs_winner,
        "results": clean_results,
    }


def _print_table(report: dict) -> None:
    print(f"Benchmark: {report['benchmark_id']} v{report['version']}")
    print(
        f"Dataset: {report['observation_count']} observations across {report['batch_count']} batches, "
        f"{report['target_count']} targets"
    )
    print(
        f"{'Variant':26s} {'OwnerAcc':>8s} {'FormAcc':>8s} {'DedupF1':>8s} "
        f"{'Leaks':>6s} {'Digest':>6s} {'Tok/obs':>8s} {'ms/batch':>8s} {'Gate':>6s}"
    )
    for r in report["results"]:
        gate = "PASS" if r["passed_gates"] else "FAIL"
        print(
            f"{r['variant']:26s} {r['owner_accuracy']*100:7.1f}% {r['form_accuracy']*100:7.1f}% "
            f"{r['dedup_f1']*100:7.1f}% {r['boundary_leaks']:6d} {r['digest_item_count']:6d} "
            f"{r['avg_prompt_tokens']:8.1f} {r['ms_per_batch']:8.2f} {gate:>6s}"
        )
    print(f"Winner: {report['winner'] or 'none'}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Run Track B (B4) digest router benchmark.")
    ap.add_argument("--json", action="store_true", help="Emit JSON report.")
    ap.add_argument("--repeats", type=int, default=20, help="Timing repeat count.")
    args = ap.parse_args()
    report = run_benchmark(bench_repeats=args.repeats)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_table(report)
    return 0 if report["winner"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
