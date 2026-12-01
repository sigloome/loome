#!/usr/bin/env python3
"""Track B Benchmark Runner: SEL-1..SEL-12 Test Selection Policies.

Usage:
    python3 -B dev/bench/test_selection/run_bench.py
    python3 -B dev/bench/test_selection/run_bench.py --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from variants import VARIANTS  # noqa: E402

CORPUS = HERE / "corpus.json"
PASS_GATES = {
    "min_scenario_pass_pct": 100.0,
    "max_sel12_mask_escapes": 0,
    "max_false_blocks": 0,
    "max_quarantine_leaks": 0,
}


def score_variant(name: str, fn, scenarios: list[dict]) -> dict:
    passed = 0
    sel12_escapes = 0
    false_blocks = 0
    quarantine_leaks = 0
    details = []

    for sc in scenarios:
        out = fn(sc)
        exp = sc["expected"]
        errs = []
        if out["mode"] != exp["mode"]:
            errs.append(f"mode {out['mode']} != {exp['mode']}")
        if out["error"] != exp["error"]:
            errs.append(f"error {out['error']} != {exp['error']}")
            if exp["error"] == "empty_selection" and out["error"] is None:
                sel12_escapes += 1
            if exp["error"] is None and out["error"] == "empty_selection":
                false_blocks += 1
        if exp["error"] is None and out["error"] is None:
            for f in exp.get("must_include", []):
                if f not in out["files"]:
                    errs.append(f"missing {f}")
            for f in exp.get("must_exclude", []):
                if f in out["files"]:
                    errs.append(f"unexpected {f}")
                    if f in (sc["config"].get("quarantine") or []):
                        quarantine_leaks += 1
            if "unmapped" in exp and out["unmapped"] != exp["unmapped"]:
                errs.append(f"unmapped {out['unmapped']} != {exp['unmapped']}")
            if "quarantined" in exp and out["quarantined"] != exp["quarantined"]:
                errs.append(f"quarantined {out['quarantined']} != {exp['quarantined']}")
            if "risk_omitted" in exp and out["risk_omitted"] != exp["risk_omitted"]:
                errs.append(f"risk_omitted {out['risk_omitted']} != {exp['risk_omitted']}")
        ok = not errs
        if ok:
            passed += 1
        details.append({"id": sc["id"], "ok": ok, "errors": errs})

    pct = round(100.0 * passed / len(scenarios), 1)
    gate_pass = (
        pct >= PASS_GATES["min_scenario_pass_pct"]
        and sel12_escapes <= PASS_GATES["max_sel12_mask_escapes"]
        and false_blocks <= PASS_GATES["max_false_blocks"]
        and quarantine_leaks <= PASS_GATES["max_quarantine_leaks"]
    )
    return {
        "variant": name,
        "passed": passed,
        "total": len(scenarios),
        "pass_pct": pct,
        "sel12_mask_escapes": sel12_escapes,
        "false_blocks": false_blocks,
        "quarantine_leaks": quarantine_leaks,
        "gate_pass": gate_pass,
        "details": details,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    data = json.loads(CORPUS.read_text(encoding="utf-8"))
    results = [score_variant(name, fn, data["scenarios"]) for name, fn in VARIANTS.items()]
    winners = [r["variant"] for r in results if r["gate_pass"]]
    report = {"manifest": data["manifest"], "pass_gates": PASS_GATES, "results": results, "winners": winners}
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"Benchmark: {data['manifest']['id']} ({len(data['scenarios'])} scenarios)")
        for r in results:
            status = "PASS" if r["gate_pass"] else "FAIL"
            print(f"  {r['variant']:28s} {status}  {r['passed']}/{r['total']} ({r['pass_pct']}%) "
                  f"sel12_escapes={r['sel12_mask_escapes']} false_blocks={r['false_blocks']} q_leaks={r['quarantine_leaks']}")
            for d in r["details"]:
                if not d["ok"]:
                    print(f"    - {d['id']}: {', '.join(d['errors'])}")
        print(f"Winners: {', '.join(winners) or 'none'}")
    return 0 if winners else 1


if __name__ == "__main__":
    raise SystemExit(main())
