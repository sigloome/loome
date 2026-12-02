#!/usr/bin/env python3
"""Track B (B3) Benchmark Runner: Multi-host Shell Read-Command Extraction.

Compares competing extraction pipelines (V1_regex, V2_shell_ast, V3_hybrid_allowlist)
on a pre-registered multi-host corpus (`corpus.json`).

Usage:
    python3 -B dev/bench/doc_read_telemetry/run_bench.py
    python3 -B dev/bench/doc_read_telemetry/run_bench.py --json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from pipelines import ManagedDocRegistry, PIPELINES, make_dedup_key  # noqa: E402

CORPUS_PATH = HERE / "corpus.json"

PASS_GATES = {
    "min_f1": 0.95,
    "min_codex_f1": 0.95,
    "max_fpr": 0.0,
    "max_write_confusion": 0.0,
    "max_dedup_error": 0.0,
}


def load_corpus(path: Path = CORPUS_PATH) -> tuple[dict, ManagedDocRegistry, list[dict]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    manifest = raw["manifest"]
    registry = ManagedDocRegistry(
        managed_docs=manifest["managed_docs"],
        workspace_root=manifest["workspace_root"],
        fake_home=manifest.get("fake_home", "/home/devuser"),
    )
    return manifest, registry, raw["events"]


def _prf(tp: int, fp: int, fn: int) -> tuple[float, float, float]:
    prec = tp / (tp + fp) if (tp + fp) > 0 else 1.0
    rec = tp / (tp + fn) if (tp + fn) > 0 else 1.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    return prec, rec, f1


def evaluate_pipeline(name: str, fn, events: list[dict], registry: ManagedDocRegistry, bench_repeats: int = 40) -> dict:
    tp = fp = fn_count = 0
    neg_total = neg_fp_events = 0
    write_total = write_fp_events = 0
    per_host: dict[str, dict[str, int]] = {}
    failures: list[dict] = []

    # Track unique dedup_keys across all events (testing Hook + Transcript idempotency)
    expected_dedup_keys: set[str] = set()
    observed_dedup_keys: set[str] = set()
    dedup_pair_expected: set[str] = set()
    dedup_pair_observed: list[str] = []

    for ev in events:
        host = ev["host"]
        bucket = per_host.setdefault(host, {"tp": 0, "fp": 0, "fn": 0, "events": 0})
        bucket["events"] += 1

        exp_set = set(ev["expected_reads"])
        hits = fn(ev, registry)
        got_set = {h.canonical_path for h in hits}

        for p in exp_set:
            key = make_dedup_key(host, ev["session_id"], ev["call_id"], p)
            expected_dedup_keys.add(key)
            if ev.get("category") == "dedup_pair":
                dedup_pair_expected.add(key)
        for h in hits:
            observed_dedup_keys.add(h.dedup_key)
            if ev.get("category") == "dedup_pair":
                dedup_pair_observed.append(h.dedup_key)

        ev_tp = len(exp_set & got_set)
        ev_fp = len(got_set - exp_set)
        ev_fn = len(exp_set - got_set)

        tp += ev_tp
        fp += ev_fp
        fn_count += ev_fn
        bucket["tp"] += ev_tp
        bucket["fp"] += ev_fp
        bucket["fn"] += ev_fn

        if not exp_set:
            neg_total += 1
            if ev_fp > 0:
                neg_fp_events += 1
        if ev.get("category") == "write_trap":
            write_total += 1
            if ev_fp > 0:
                write_fp_events += 1

        if ev_fp > 0 or ev_fn > 0:
            failures.append({
                "id": ev["id"],
                "host": host,
                "category": ev.get("category"),
                "expected": sorted(exp_set),
                "got": sorted(got_set),
            })

    prec, rec, f1 = _prf(tp, fp, fn_count)
    fpr = neg_fp_events / neg_total if neg_total else 0.0
    write_confusion = write_fp_events / write_total if write_total else 0.0

    # Dedup check: every dedup_pair event should emit the exact same dedup_key as its partner
    # and the total unique dedup_key set over the dedup_pair keys must equal expected_dedup_keys.
    dedup_missing = len(dedup_pair_expected - observed_dedup_keys)
    dedup_extra_keys = len(set(dedup_pair_observed) - dedup_pair_expected)
    dedup_error_rate = (dedup_missing + dedup_extra_keys) / max(len(dedup_pair_expected), 1)

    # Latency benchmark: measure warm runs, normalize to ms / 1,000 events
    for ev in events:
        fn(ev, registry)
    t0 = time.perf_counter()
    for _ in range(bench_repeats):
        for ev in events:
            fn(ev, registry)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ms_per_1k = elapsed_ms / (bench_repeats * len(events)) * 1000.0

    host_scores = {}
    for host, counts in sorted(per_host.items()):
        hp, hr, hf1 = _prf(counts["tp"], counts["fp"], counts["fn"])
        host_scores[host] = {
            "events": counts["events"],
            "precision": round(hp, 4),
            "recall": round(hr, 4),
            "f1": round(hf1, 4),
        }

    codex_f1 = host_scores.get("codex", {}).get("f1", 0.0)
    passed_gates = (
        f1 >= PASS_GATES["min_f1"]
        and codex_f1 >= PASS_GATES["min_codex_f1"]
        and fpr <= PASS_GATES["max_fpr"]
        and write_confusion <= PASS_GATES["max_write_confusion"]
        and dedup_error_rate <= PASS_GATES["max_dedup_error"]
    )

    return {
        "pipeline": name,
        "tp": tp,
        "fp": fp,
        "fn": fn_count,
        "precision": round(prec, 4),
        "recall": round(rec, 4),
        "f1": round(f1, 4),
        "fpr_negatives": round(fpr, 4),
        "neg_fp_events": neg_fp_events,
        "neg_total_events": neg_total,
        "write_confusion_rate": round(write_confusion, 4),
        "write_fp_events": write_fp_events,
        "write_total_events": write_total,
        "dedup_error_rate": round(dedup_error_rate, 4),
        "ms_per_1k_events": round(ms_per_1k, 2),
        "per_host": host_scores,
        "passed_gates": passed_gates,
        "failure_count": len(failures),
        "failures": failures,
    }


def run_benchmark(corpus_path: Path = CORPUS_PATH, bench_repeats: int = 40) -> dict:
    manifest, registry, events = load_corpus(corpus_path)
    results = [
        evaluate_pipeline(name, fn, events, registry, bench_repeats=bench_repeats)
        for name, fn in PIPELINES.items()
    ]
    # Rank strictly by pass-gate compliance, then F1, then lowest FPR, then lowest latency.
    ranked = sorted(
        results,
        key=lambda r: (r["passed_gates"], r["f1"], -r["fpr_negatives"], -r["ms_per_1k_events"]),
        reverse=True,
    )
    winner = ranked[0]["pipeline"]
    return {
        "benchmark_id": manifest["benchmark_id"],
        "version": manifest["version"],
        "event_count": len(events),
        "managed_doc_count": len(manifest["managed_docs"]),
        "pass_gates": PASS_GATES,
        "winner": winner,
        "results": results,
    }


def format_table(report: dict) -> str:
    lines = [
        f"Benchmark: {report['benchmark_id']} v{report['version']} "
        f"({report['event_count']} events, {report['managed_doc_count']} managed docs)",
        "",
        "| Pipeline | Precision | Recall | F1 | FPR (Neg) | Write-Conf | Dedup Err | ms/1k ev | Codex F1 | Gate |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |",
    ]
    for r in report["results"]:
        codex_f1 = r["per_host"].get("codex", {}).get("f1", 0.0)
        gate = "PASS" if r["passed_gates"] else "FAIL"
        lines.append(
            f"| {r['pipeline']} | {r['precision']*100:.1f}% | {r['recall']*100:.1f}% | "
            f"{r['f1']*100:.1f}% | {r['fpr_negatives']*100:.1f}% | {r['write_confusion_rate']*100:.1f}% | "
            f"{r['dedup_error_rate']*100:.1f}% | {r['ms_per_1k_events']:.2f} | "
            f"{codex_f1*100:.1f}% | {gate} |"
        )
    lines.append("")
    lines.append(f"Winner: {report['winner']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Track B B3 doc read telemetry benchmark.")
    parser.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")
    parser.add_argument("--repeats", type=int, default=40, help="Latency benchmark repeats.")
    args = parser.parse_args(argv)

    report = run_benchmark(bench_repeats=args.repeats)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
