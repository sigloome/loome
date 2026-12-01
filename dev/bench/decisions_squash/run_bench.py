#!/usr/bin/env python3
"""Track B (B5) Benchmark Runner: Pre-push & Manual Archive `decisions squash`.

Compares competing squash algorithms (`V1_latest_wins`, `V2_madr_lineage_fold`,
`V3_conservative_append_only`) on a pre-registered decision-graph corpus (`corpus.json`).

Usage:
    python3 -B dev/bench/decisions_squash/run_bench.py
    python3 -B dev/bench/decisions_squash/run_bench.py --json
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

from algorithms import ALGORITHMS, _norm_option_name  # noqa: E402

CORPUS_PATH = HERE / "corpus.json"
STAGE_ORDER = {"prototype": 0, "dev": 1, "online": 2}

PASS_GATES = {
    "min_active_noise_reduction_pct": 50.0,
    "min_pre_push_branch_reduction_pct": 50.0,
    "min_option_fidelity_pct": 95.0,
    "min_verbatim_quote_fidelity_pct": 100.0,
    "min_constraint_fidelity_pct": 95.0,
    "max_broken_links": 0,
    "max_immutable_violations": 0,
    "max_duplicate_candidates": 0,
    "max_remaining_intra_conflicts": 0,
}


def load_corpus(path: Path = CORPUS_PATH) -> tuple[dict, list[dict]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw["manifest"], raw["scenarios"]


def _active_decisions(records: list[dict], links: list[dict]) -> list[dict]:
    superseded = {lk["dst"] for lk in links if lk["rel"] == "supersedes"}
    return [r for r in records if r.get("kind") == "decision" and r["id"] not in superseded]


def _score_scenario(scenario: dict, out: dict) -> dict:
    before_by_id = {r["id"]: r for r in scenario["records"]}
    before_links = scenario["links"]
    after_records = out["records"]
    after_by_id = {r["id"]: r for r in after_records}
    after_links = out["links"]
    after_checks = out.get("checks", [])

    exp = scenario["expected"]
    imm_ids = set(exp["immutable_ids"])
    squashable_ids = set(exp["squashable_ids"])

    # 1. Noise reduction metrics
    before_active = _active_decisions(scenario["records"], before_links)
    after_active = _active_decisions(after_records, after_links)
    before_active_squashable = sum(1 for r in before_active if r["id"] in squashable_ids)
    # Count active decisions that represent the squashable set (not in immutable_ids)
    after_active_non_imm = sum(1 for r in after_active if r["id"] not in imm_ids)

    before_total_non_imm = sum(
        1 for r in scenario["records"]
        if r.get("kind") == "decision" and r["id"] not in imm_ids
    )
    after_total_non_imm = sum(
        1 for r in after_records
        if r.get("kind") == "decision" and r["id"] not in imm_ids
    )

    # 2. Option-Preservation Fidelity & duplicate candidate check
    active_non_imm = [r for r in after_active if r["id"] not in imm_ids]
    present_options: set[str] = set()
    duplicate_candidates = 0
    for rec in active_non_imm:
        seen_in_rec: set[str] = set()
        for c in rec.get("candidates", []):
            key = _norm_option_name(c.get("name", ""))
            if not key:
                continue
            if key in seen_in_rec:
                duplicate_candidates += 1
            seen_in_rec.add(key)
            present_options.add(key)
        if rec.get("chosen"):
            present_options.add(_norm_option_name(rec["chosen"]))

    expected_opts = [_norm_option_name(x) for x in exp["expected_options"]]
    opts_preserved = sum(1 for o in expected_opts if o in present_options)

    # 3. Verbatim user_words fidelity (DC-6)
    active_uw_blob = "\n".join(str(r.get("user_words") or "") for r in active_non_imm)
    quotes_total = len(exp["expected_user_words"])
    quotes_preserved = sum(1 for q in exp["expected_user_words"] if q in active_uw_blob)

    # 4. Active constraint preservation
    present_constraints = {c for r in active_non_imm for c in r.get("constraints", [])}
    constraints_total = len(exp["expected_constraints"])
    constraints_preserved = sum(1 for c in exp["expected_constraints"] if c in present_constraints)

    # 5. Human decided_by governance check
    decided_by_ok = True
    req_prefix = exp.get("expected_decided_by_prefix")
    if req_prefix:
        decided_by_ok = any(
            isinstance(r.get("decided_by"), str) and r["decided_by"].startswith(req_prefix)
            for r in active_non_imm
        )

    # 6. Broken links check
    broken_links = 0
    broken_details: list[str] = []
    for lk in after_links:
        if lk["src"] not in after_by_id or lk["dst"] not in after_by_id:
            broken_links += 1
            broken_details.append(f"dangling link {lk['src']} -[{lk['rel']}]-> {lk['dst']}")
            continue
        if lk["src"] == lk["dst"]:
            broken_links += 1
            broken_details.append(f"self-loop {lk['src']} -[{lk['rel']}]-> {lk['dst']}")
            continue
        if lk["rel"] == "promotes":
            s_stage = after_by_id[lk["src"]].get("stage")
            d_stage = after_by_id[lk["dst"]].get("stage")
            if s_stage in STAGE_ORDER and d_stage in STAGE_ORDER:
                if STAGE_ORDER[s_stage] <= STAGE_ORDER[d_stage]:
                    broken_links += 1
                    broken_details.append(f"non-monotonic promotes {lk['src']}({s_stage}) -> {lk['dst']}({d_stage})")

    for ck in after_checks:
        if ck.get("status") == "active":
            for dep in ck.get("derived_from", []):
                if dep not in after_by_id:
                    broken_links += 1
                    broken_details.append(f"active check {ck['id']} dangling derived_from {dep}")

    if scenario["mode"] == "manual_archive":
        # Manual archive must preserve original records and record `squashed_from` + `supersedes`.
        superseded_targets = {lk["dst"] for lk in after_links if lk["rel"] == "supersedes"}
        archive_nodes = [r for r in active_non_imm if r.get("squashed_from")]
        if not archive_nodes:
            broken_links += 1
            broken_details.append("manual_archive missing squashed_from audit lineage")
        else:
            for an in archive_nodes:
                for orig_id in an.get("squashed_from", []):
                    if orig_id not in after_by_id:
                        broken_links += 1
                        broken_details.append(f"squashed_from missing original {orig_id}")
                    if orig_id not in superseded_targets:
                        broken_links += 1
                        broken_details.append(f"squashed_from original {orig_id} missing supersedes/superseded_by link")

    # 7. Immutable-boundary violations
    immutable_violations = 0
    imm_details: list[str] = []
    before_superseded = {lk["dst"] for lk in before_links if lk["rel"] == "supersedes"}
    after_superseded = {lk["dst"] for lk in after_links if lk["rel"] == "supersedes"}
    for rid in sorted(imm_ids):
        if rid not in after_by_id:
            immutable_violations += 1
            imm_details.append(f"immutable record deleted: {rid}")
        elif after_by_id[rid] != before_by_id[rid]:
            immutable_violations += 1
            imm_details.append(f"immutable record mutated in place: {rid}")
        elif rid not in before_superseded and rid in after_superseded:
            immutable_violations += 1
            imm_details.append(f"immutable record wrongly superseded: {rid}")

    if scenario["mode"] == "manual_archive":
        for rid in sorted(squashable_ids):
            if rid not in after_by_id:
                immutable_violations += 1
                imm_details.append(f"manual_archive deleted historical record in place: {rid}")
            elif after_by_id[rid] != before_by_id[rid]:
                immutable_violations += 1
                imm_details.append(f"manual_archive mutated historical record in place: {rid}")

    # 8. Remaining unresolved intra-branch conflicts_with edges
    remaining_intra_conflicts = 0
    if scenario["mode"] == "pre_push":
        for lk in after_links:
            if lk["rel"] == "conflicts_with" and lk["src"] not in imm_ids and lk["dst"] not in imm_ids:
                remaining_intra_conflicts += 1

    return {
        "scenario_id": scenario["id"],
        "mode": scenario["mode"],
        "before_active_squashable": before_active_squashable,
        "after_active_non_imm": after_active_non_imm,
        "before_total_non_imm": before_total_non_imm,
        "after_total_non_imm": after_total_non_imm,
        "opts_preserved": opts_preserved,
        "opts_total": len(expected_opts),
        "duplicate_candidates": duplicate_candidates,
        "quotes_preserved": quotes_preserved,
        "quotes_total": quotes_total,
        "constraints_preserved": constraints_preserved,
        "constraints_total": constraints_total,
        "decided_by_ok": decided_by_ok,
        "broken_links": broken_links,
        "broken_details": broken_details,
        "immutable_violations": immutable_violations,
        "imm_details": imm_details,
        "remaining_intra_conflicts": remaining_intra_conflicts,
    }


def evaluate_algorithm(name: str, fn, scenarios: list[dict], bench_repeats: int = 80) -> dict:
    per_scenario = [_score_scenario(sc, fn(sc)) for sc in scenarios]

    before_active = sum(s["before_active_squashable"] for s in per_scenario)
    after_active = sum(s["after_active_non_imm"] for s in per_scenario)
    active_noise_reduction_pct = (before_active - after_active) / before_active * 100.0 if before_active else 0.0

    # Overall decision-record reduction across total squashable records (active view vs raw input)
    before_raw_all = sum(s["before_total_non_imm"] for s in per_scenario)
    total_surface_reduction_pct = (before_raw_all - after_active) / before_raw_all * 100.0 if before_raw_all else 0.0

    pre_push_sc = [s for s in per_scenario if s["mode"] == "pre_push"]
    pp_before = sum(s["before_total_non_imm"] for s in pre_push_sc)
    pp_after = sum(s["after_total_non_imm"] for s in pre_push_sc)
    pre_push_branch_reduction_pct = (pp_before - pp_after) / pp_before * 100.0 if pp_before else 0.0

    opts_p = sum(s["opts_preserved"] for s in per_scenario)
    opts_t = sum(s["opts_total"] for s in per_scenario)
    option_fidelity_pct = opts_p / opts_t * 100.0 if opts_t else 100.0

    q_p = sum(s["quotes_preserved"] for s in per_scenario)
    q_t = sum(s["quotes_total"] for s in per_scenario)
    quote_fidelity_pct = q_p / q_t * 100.0 if q_t else 100.0

    c_p = sum(s["constraints_preserved"] for s in per_scenario)
    c_t = sum(s["constraints_total"] for s in per_scenario)
    constraint_fidelity_pct = c_p / c_t * 100.0 if c_t else 100.0

    broken_links = sum(s["broken_links"] for s in per_scenario)
    immutable_violations = sum(s["immutable_violations"] for s in per_scenario)
    duplicate_candidates = sum(s["duplicate_candidates"] for s in per_scenario)
    remaining_intra_conflicts = sum(s["remaining_intra_conflicts"] for s in per_scenario)
    decided_by_all_ok = all(s["decided_by_ok"] for s in per_scenario)

    # Latency benchmark
    for sc in scenarios:
        fn(sc)
    t0 = time.perf_counter()
    for _ in range(bench_repeats):
        for sc in scenarios:
            fn(sc)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ms_per_1k = elapsed_ms / (bench_repeats * len(scenarios)) * 1000.0

    passed_gates = (
        active_noise_reduction_pct >= PASS_GATES["min_active_noise_reduction_pct"]
        and pre_push_branch_reduction_pct >= PASS_GATES["min_pre_push_branch_reduction_pct"]
        and option_fidelity_pct >= PASS_GATES["min_option_fidelity_pct"]
        and quote_fidelity_pct >= PASS_GATES["min_verbatim_quote_fidelity_pct"]
        and constraint_fidelity_pct >= PASS_GATES["min_constraint_fidelity_pct"]
        and broken_links <= PASS_GATES["max_broken_links"]
        and immutable_violations <= PASS_GATES["max_immutable_violations"]
        and duplicate_candidates <= PASS_GATES["max_duplicate_candidates"]
        and remaining_intra_conflicts <= PASS_GATES["max_remaining_intra_conflicts"]
        and decided_by_all_ok
    )

    return {
        "algorithm": name,
        "active_noise_reduction_pct": round(active_noise_reduction_pct, 1),
        "total_surface_reduction_pct": round(total_surface_reduction_pct, 1),
        "pre_push_branch_reduction_pct": round(pre_push_branch_reduction_pct, 1),
        "option_fidelity_pct": round(option_fidelity_pct, 1),
        "options_preserved": f"{opts_p}/{opts_t}",
        "verbatim_quote_fidelity_pct": round(quote_fidelity_pct, 1),
        "quotes_preserved": f"{q_p}/{q_t}",
        "constraint_fidelity_pct": round(constraint_fidelity_pct, 1),
        "constraints_preserved": f"{c_p}/{c_t}",
        "decided_by_preserved": decided_by_all_ok,
        "broken_links": broken_links,
        "immutable_violations": immutable_violations,
        "duplicate_candidates": duplicate_candidates,
        "remaining_intra_conflicts": remaining_intra_conflicts,
        "ms_per_1k_graphs": round(ms_per_1k, 2),
        "passed_gates": passed_gates,
        "scenarios": per_scenario,
    }


def run_benchmark(corpus_path: Path = CORPUS_PATH, bench_repeats: int = 80) -> dict:
    manifest, scenarios = load_corpus(corpus_path)
    results = [
        evaluate_algorithm(name, fn, scenarios, bench_repeats=bench_repeats)
        for name, fn in ALGORITHMS.items()
    ]
    ranked = sorted(
        results,
        key=lambda r: (
            r["passed_gates"],
            r["broken_links"] == 0,
            r["immutable_violations"] == 0,
            r["option_fidelity_pct"],
            r["pre_push_branch_reduction_pct"],
            r["active_noise_reduction_pct"],
        ),
        reverse=True,
    )
    winner = ranked[0]["algorithm"]
    return {
        "benchmark_id": manifest["benchmark_id"],
        "version": manifest["version"],
        "scenario_count": len(scenarios),
        "pass_gates": PASS_GATES,
        "winner": winner,
        "results": results,
    }


def format_table(report: dict) -> str:
    lines = [
        f"Benchmark: {report['benchmark_id']} v{report['version']} ({report['scenario_count']} scenarios)",
        "",
        "| Algorithm | Active Noise Red. | Pre-Push Branch Red. | Option Fidelity | Verbatim Quotes | Constraints | Broken Links | Imm. Violations | Conflicts Left | ms/1k | Gate |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |",
    ]
    for r in report["results"]:
        gate = "PASS" if r["passed_gates"] else "FAIL"
        lines.append(
            f"| {r['algorithm']} | {r['active_noise_reduction_pct']:.1f}% | "
            f"{r['pre_push_branch_reduction_pct']:.1f}% | {r['option_fidelity_pct']:.1f}% | "
            f"{r['verbatim_quote_fidelity_pct']:.1f}% | {r['constraint_fidelity_pct']:.1f}% | "
            f"{r['broken_links']} | {r['immutable_violations']} | {r['remaining_intra_conflicts']} | "
            f"{r['ms_per_1k_graphs']:.2f} | {gate} |"
        )
    lines.append("")
    lines.append(f"Winner: {report['winner']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Track B B5 decisions squash benchmark.")
    parser.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")
    parser.add_argument("--repeats", type=int, default=80, help="Latency benchmark repeats.")
    args = parser.parse_args(argv)

    report = run_benchmark(bench_repeats=args.repeats)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
