#!/usr/bin/env python3
"""Track B Benchmark Scorer: Rubric Architecture for Chain Coverage & Completeness.

Scores LLM review outputs produced under competing rubric variants:
  - R1_monolithic: TD-1..12 + TA-1..12 + TC-1..4 in one 28-clause doc (violates IFScale <=25)
  - R2_split_by_evidence: separate test-coverage-rubric.md (TA-1..12 + TC-1..4 = 16 clauses <=25)
  - R3_compact_merged: 6-clause condensed subset merged into verification.md (24 clauses)

Usage:
    python3 -B dev/bench/test_coverage_rubric/run_bench.py --results <results.json>
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORPUS_PATH = HERE / "corpus.json"

VARIANT_META = {
    "R1_monolithic": {"clause_count": 28, "ifscale_limit": 25},
    "R2_split_by_evidence": {"clause_count": 16, "ifscale_limit": 25},
    "R3_compact_merged": {"clause_count": 24, "ifscale_limit": 25},
}

PASS_GATES = {
    "min_must_fix_recall_pct": 90.0,
    "min_overall_recall_pct": 85.0,
    "max_control_false_positives": 0,
    "require_ifscale_compliant": True,
}


def score(corpus: dict, results_by_variant: dict) -> dict:
    cases = {c["id"]: c for c in corpus["cases"]}
    scored = []
    for variant, case_preds in results_by_variant.items():
        meta = VARIANT_META[variant]
        mf_total = mf_hit = all_total = all_hit = control_fp = 0
        per_case = []
        for cid, case in cases.items():
            pred = case_preds.get(cid, {})
            detected = set(pred.get("detected_codes", []))
            fp_count = max(int(pred.get("control_must_fix_fp", 0)), len(detected)) if not case["expected_defects"] else 0
            if not case["expected_defects"]:
                control_fp += fp_count
            case_missed = []
            for d in case["expected_defects"]:
                all_total += 1
                if d["must_fix"]:
                    mf_total += 1
                if d["code"] in detected:
                    all_hit += 1
                    if d["must_fix"]:
                        mf_hit += 1
                else:
                    case_missed.append(d["code"])
            per_case.append({
                "case_id": cid,
                "missed": case_missed,
                "control_must_fix_fp": fp_count if not case["expected_defects"] else 0,
                "clauses_evaluated": pred.get("clauses_evaluated", 0),
            })
        mf_pct = round(100.0 * mf_hit / mf_total, 1) if mf_total else 100.0
        all_pct = round(100.0 * all_hit / all_total, 1) if all_total else 100.0
        ifscale_ok = meta["clause_count"] <= meta["ifscale_limit"]
        gate_pass = (
            mf_pct >= PASS_GATES["min_must_fix_recall_pct"]
            and all_pct >= PASS_GATES["min_overall_recall_pct"]
            and control_fp <= PASS_GATES["max_control_false_positives"]
            and (ifscale_ok if PASS_GATES["require_ifscale_compliant"] else True)
        )
        scored.append({
            "variant": variant,
            "clause_count": meta["clause_count"],
            "ifscale_compliant": ifscale_ok,
            "must_fix_recall_pct": mf_pct,
            "must_fix_hit": f"{mf_hit}/{mf_total}",
            "overall_recall_pct": all_pct,
            "overall_hit": f"{all_hit}/{all_total}",
            "control_false_positives": control_fp,
            "gate_pass": gate_pass,
            "per_case": per_case,
        })
    winners = [s["variant"] for s in scored if s["gate_pass"]]
    return {"manifest": corpus["manifest"], "pass_gates": PASS_GATES, "results": scored, "winners": winners}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", required=True, help="JSON file mapping variant -> case_id -> prediction")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    preds = json.loads(Path(args.results).read_text(encoding="utf-8"))
    report = score(corpus, preds)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"Benchmark: {corpus['manifest']['id']} ({len(corpus['cases'])} cases)")
        for r in report["results"]:
            status = "PASS" if r["gate_pass"] else "FAIL"
            print(f"  {r['variant']:22s} {status}  must_fix={r['must_fix_hit']} ({r['must_fix_recall_pct']}%) "
                  f"overall={r['overall_hit']} ({r['overall_recall_pct']}%) "
                  f"control_fp={r['control_false_positives']} clauses={r['clause_count']} "
                  f"ifscale={'ok' if r['ifscale_compliant'] else 'OVER'}")
            for pc in r["per_case"]:
                if pc["missed"] or pc["control_must_fix_fp"]:
                    print(f"    - {pc['case_id']}: missed={pc['missed']} fp={pc['control_must_fix_fp']}")
        print(f"Winners: {', '.join(report['winners']) or 'none'}")
    return 0 if report["winners"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
