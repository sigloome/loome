#!/usr/bin/env python3
"""Recompute speed-rubric evidence offline. A reviewer checks scope and trace authenticity."""
import argparse
import json
import math
import shlex
import statistics
import sys
from pathlib import Path


def present(value):
    return isinstance(value, str) and bool(value.strip())


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def positive(value):
    return type(value) in (int, float) and 0 < value < math.inf


def summarize(samples):
    if not isinstance(samples, list) or len(samples) < 2 or not all(map(positive, samples)):
        return None
    ordered = sorted(samples)
    return {"n": len(samples), "p50_ms": statistics.median(ordered),
            "p95_ms": ordered[math.ceil(len(samples) * .95) - 1], "max_ms": ordered[-1]}


def evaluate(data):
    """Return all failing IDs and measured distributions, including slow results."""
    issues, stats, excluded = [], {}, {}
    scope, rows = data.get("scope"), data.get("rows")
    if not isinstance(scope, list) or not isinstance(rows, dict):
        raise ValueError("expected a scope array and rows object")
    if not scope and not rows and present(data.get("no_scope_reason")):
        return {"verdict": "N/A", "reason": data["no_scope_reason"]}
    if (not scope or "no_scope_reason" in data or not all(map(present, scope))
            or len(set(scope)) != len(scope) or set(scope) != set(rows)):
        issues.append("SP-1: reconcile scope and rows")
    for key, row in rows.items():
        kind, _, name = key.partition(":")
        if kind not in ("web", "app", "mini", "api") or not present(name) or not isinstance(row, dict):
            issues.append(f"SP-1: invalid row {key}")
            continue
        if row.get("status") == "na" and present(row.get("reason")) and set(row) == {"status", "reason"}:
            excluded[key] = row["reason"]
            continue
        if row.get("status") != "measured":
            issues.append(f"SP-2: {key} unmeasured")
            continue
        metric = "response" if kind == "api" else "usable"
        if row.get("metric") != metric or not present(row.get("boundary")):
            issues.append(f"SP-2: {key} needs {metric} boundary")
        budgets = row.get("p95_limit_ms")
        if not isinstance(budgets, dict) or not present(row.get("basis")):
            issues.append(f"SP-1: {key} needs justified limits")
            continue
        if type(row.get("slow_fix", False)) is not bool:
            issues.append(f"SP-4: {key} slow_fix must be boolean")
        fixing = "before" in row or row.get("slow_fix") is True
        if fixing and not all(present(row.get(k)) for k in ("cause", "change", "regression")):
            issues.append(f"SP-4: {key} needs cause, change and regression proof")
        stats[key] = {}
        for stage in (("before", "current") if fixing else ("current",)):
            run = row.get(stage)
            if not isinstance(run, dict) or run.get("real") is not True or not all(
                    present(run.get(k)) for k in ("version", "conditions", "trace")):
                issues.append(f"SP-2: {key} needs real {stage} evidence")
                continue
            counts = {k: run.get(k) for k in ("errors", "timeouts")}
            if (any(type(n) is not int or n < 0 for n in counts.values())
                    or (stage == "current" and any(counts.values()))):
                issues.append(f"SP-3: {key} {stage} check failures and timeouts")
            stats[key][stage] = {}
            stats[key][stage + "_failures"] = counts
            for mode in ("cold", "warm"):
                summary = summarize(run.get(mode))
                limit = budgets.get(mode)
                if not summary or not positive(limit):
                    issues.append(f"SP-3: {key} {stage} needs repeated {mode} samples and limit")
                    continue
                stats[key][stage][mode] = summary
                if stage == "current" and summary["p95_ms"] > limit:
                    issues.append(f"SP-4: {key} {mode} p95 exceeds {limit} ms")
        if fixing and "before" in stats[key] and "current" in stats[key]:
            before, current = row["before"], row["current"]
            if before["conditions"] != current["conditions"] or before["trace"].strip() == current["trace"].strip():
                issues.append(f"SP-4: {key} retest under identical conditions with a new trace")
            if not any(s["p95_ms"] > budgets[m] for m, s in stats[key]["before"].items()):
                issues.append(f"SP-4: {key} missing red baseline")
            for mode in stats[key]["before"].keys() & stats[key]["current"].keys():
                old, new = stats[key]["before"][mode], stats[key]["current"][mode]
                if old["n"] != new["n"]:
                    issues.append(f"SP-4: {key} {mode} sample counts differ")
                new["delta_p95_ms"] = new["p95_ms"] - old["p95_ms"]
    verdict = "BLOCK" if issues else ("PASS" if stats else "N/A")
    return {"verdict": verdict, "issues": issues, "stats": stats, "excluded": excluded}


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="0 PASS/N/A, 1 BLOCK, 2 invalid input.")
    parser.add_argument("--evidence", required=True, type=Path, help="JSON per speed-rubric.md")
    parser.add_argument("--brief", action="store_true", help="omit distributions")
    args = parser.parse_args()
    try:
        data = json.loads(args.evidence.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        report = evaluate(data)
    except (OSError, ValueError, OverflowError) as error:
        parser.error(str(error))
    if args.brief:
        report.pop("stats", None)
    if report["verdict"] == "BLOCK":
        report["retry"] = shlex.join([sys.executable, "-B", *sys.argv])
    print(json.dumps(report, ensure_ascii=False))
    return int(report["verdict"] == "BLOCK")


if __name__ == "__main__":
    sys.exit(main())
