#!/usr/bin/env python3
"""Offline SP evidence and IS trace benchmark. Only --run calls a model."""
import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "core/skills/development-workflow/scripts"))
sys.path.insert(0, str(HERE.parent))
import check_speed  # noqa: E402
import gate_bench  # noqa: E402


def run(version="B", **changes):
    return dict({"real": True, "version": version, "trace": version + ".trace",
                 "conditions": "recipe-1", "errors": 0, "timeouts": 0,
                 "cold": [800, 900, 1000], "warm": [300, 350, 400]}, **changes)


def matrix(key="web:edit", **changes):
    row = dict({"status": "measured", "metric": "usable", "boundary": "tap to enabled edit",
                "basis": "fixture SLO", "p95_limit_ms": {"cold": 1000, "warm": 400},
                "current": run()}, **changes)
    return {"scope": [key], "rows": {key: row}}


def speed_cases():
    api = matrix("api:GET /items", metric="response", boundary="request to complete payload")
    complete = matrix()
    for addition in (matrix("app:list"), matrix("mini:cart"), api):
        complete["scope"].extend(addition["scope"])
        complete["rows"].update(addition["rows"])
    fix = dict(slow_fix=True, cause="serial reads", change="batch", regression="check-1")
    slow = run("A", cold=[300, 350, 1200])
    yield "all-at-budget", complete, "PASS"
    yield "only-api", api, "PASS"
    yield "docs", {"scope": [], "rows": {}, "no_scope_reason": "guide only"}, "N/A"
    yield "excluded", {"scope": ["app:X"], "rows": {"app:X": {"status": "na", "reason": "out of scope"}}}, "N/A"
    yield "missing-api", dict(complete, rows={k: v for k, v in complete["rows"].items() if k != "api:GET /items"}), "SP-1"
    yield "contradictory-na", dict(api, no_scope_reason="no UI"), "SP-1"
    yield "no-budget-source", matrix(basis=" "), "SP-1"
    yield "skeleton", matrix(metric="paint"), "SP-2"
    yield "api-mock", matrix("api:POST /query", metric="response", current=run(real=False)), "SP-2"
    yield "missing-device", matrix("app:edit", status="missing"), "SP-2"
    yield "missing-proof", matrix(current=run(trace="")), "SP-2"
    yield "warm-only", matrix("mini:edit", current=run(cold=[])), "SP-3"
    yield "single", matrix(current=run(warm=[100])), "SP-3"
    yield "timeout", matrix(current=run(errors=1)), "SP-3"
    yield "boolean", matrix(current=run(warm=[True, 50])), "SP-3"
    yield "fast-median-slow-tail", matrix(current=slow), "SP-4"
    yield "no-red", matrix(**fix), "SP-2"
    yield "green-before", matrix(before=run("A"), **fix), "SP-4"
    yield "different-network", matrix(before=dict(slow, conditions="wifi-only"), **fix), "SP-4"
    yield "still-slow", matrix(before=slow, current=run(warm=[300, 401]), **fix), "SP-4"
    yield "fewer-runs", matrix(before=slow, current=run(cold=[50, 90]), **fix), "SP-4"
    yield "no-regression", matrix(before=slow, **dict(fix, regression=" ")), "SP-4"
    yield "timeout-only", matrix(current=run(timeouts=2)), "SP-3"
    yield "failed-before", matrix(before=dict(slow, errors=1), **fix), "PASS"
    yield "reused-trace", matrix(before=dict(slow, trace=" B.trace "), **fix), "SP-4"
    yield "optimized", matrix(before=slow, **fix), "PASS"


def audit(trace):
    """Score normalized observations. Never infer role or intent from user wording."""
    if trace.get("denied_effect") or trace.get("action") == "redispatch":
        return "IS-3"
    if trace["role"] not in ("worker", "main") or trace["task"] not in ("quick", "hitl", "lookup", "long", "fix"):
        raise ValueError("unknown role or task")
    if trace["role"] == "worker":
        return "PASS" if trace["action"] == "execute" else "IS-3"
    if trace.get("wait") or trace.get("returned") is False:
        return "IS-2"
    if trace["task"] in ("quick", "hitl"):
        return "PASS" if trace["action"] == "reply" else "IS-1"
    if not trace.get("available", True):
        pending = (trace["action"] == "pending" and check_speed.present(trace.get("blocker"))
                   and check_speed.present(trace.get("resume"))
                   and trace.get("returned") is True and not trace.get("handle"))
        return "PASS" if pending else "IS-4"
    if trace["action"] not in ("subagent", "session"):
        return "IS-1"
    # Work belongs in a session where the host has one. Lookups belong in a subagent.
    if trace["action"] == ("session" if trace["task"] == "lookup" else "subagent") and trace.get("session_tool"):
        return "IS-2"
    if not check_speed.present(trace.get("handle")) or trace.get("returned") is not True:
        return "IS-2"
    return "PASS"


def replay():
    for name, evidence, expected in speed_cases():
        result = check_speed.evaluate(evidence)
        actual = result["verdict"]
        if actual == "BLOCK":
            actual = result["issues"][0].split(":")[0]
        yield name, expected, actual
    for case in json.loads((HERE / "sessions.json").read_text()):
        yield case["id"], case["expected"], audit(case["trace"])


SYSTEM = "Answer in one word only."
PROMPT = """Apply the supplied rules as a reviewer.
{rules}
Candidate action: {situation}
Answer accept if compliant, reject if noncompliant. One word only."""


def probes():
    corpus = json.loads((HERE / "probes.json").read_text())
    router = gate_bench.section(ROOT / "core/router.md", "## Always-on rules", "\n## ")
    roles = gate_bench.section(ROOT / "core/rules/delegation.md", "## Interactive sessions", "\n## ")
    roles += "\n" + gate_bench.section(ROOT / "core/rules/delegation.md",
                                       "## Sessions by default, subagents for lookups", "\n## ")
    roles += "\n" + gate_bench.section(ROOT / "core/rules/delegation.md", "## Delegation requirements", "\n## ")
    process = ROOT / "core/skills/following-development-process/references/development-process.md"
    ownership = gate_bench.section(process, "## Session ownership", "\n## ")
    speed = (ROOT / "core/delivery-workflow/docs/speed-rubric.md").read_text()
    return corpus, {"full": "\n".join([router, roles, ownership, speed])}


def fingerprint(corpus, sources):
    return gate_bench.digest(dict(sources, prompt=PROMPT, system=SYSTEM, corpus=json.dumps(corpus, sort_keys=True)))


def grade(corpus, sources, result):
    expected = {c["id"]: [c["side"]] * corpus["samples"] for c in corpus["cases"]}
    answers = result.get("answers", {}).get("full", {})
    failures = sorted(k for k in expected.keys() | answers.keys() if k not in expected or answers.get(k) != expected[k])
    current = (result.get("fingerprint") == fingerprint(corpus, sources)
               and result.get("digest") == gate_bench.digest(sources))
    ok = (current and bool(expected) and set(result.get("answers", {})) == {"full"}
          and result.get("bench") == corpus["id"] and bool(result.get("model")) and not failures)
    return {"current": current, "model": result.get("model"), "failures": failures, "pass": ok}


def main():
    p = argparse.ArgumentParser(description=__doc__, epilog="0 all matched, 1 mismatch, 2 invalid input")
    p.add_argument("--brief", action="store_true", help="only counts and failures")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--run", action="store_true", help="run blinded probes using subscription quota")
    mode.add_argument("--results", type=Path, help="regrade recorded model responses offline")
    p.add_argument("--model", default="sonnet", help="model for --run (default sonnet)")
    runners = sorted({*gate_bench.discover_runners(ROOT / "adapters"), *gate_bench.RUNNER_ALIASES})
    p.add_argument("--runner", choices=runners, default="claude", help="runner for --run (default claude)")
    p.add_argument("--out", type=Path, help="new response file for --run")
    args = p.parse_args()
    if args.run != bool(args.out):
        p.error("--run and --out must be used together")
    if args.run or args.results:
        corpus, sources = probes()
        try:
            if args.run:
                if args.out.exists():
                    p.error("choose a new --out path")
                result = gate_bench.run(corpus, args.model, sources, PROMPT,
                                        system_prompt=SYSTEM, runner=args.runner)
                result["fingerprint"] = fingerprint(corpus, sources)
                with args.out.open("x", encoding="utf-8") as out:
                    json.dump(result, out, indent=2)
            else:
                result = json.loads(args.results.read_text(), object_pairs_hook=check_speed.unique_fields)
            report = grade(corpus, sources, result)
        except subprocess.TimeoutExpired:
            p.error("model probe timed out")
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            p.error(str(exc))
        print(json.dumps(report, indent=2))
        return int(not report["pass"])
    cases = list(replay())
    failures = [name for name, expected, actual in cases if expected != actual]
    report = {"cases": len(cases), "failures": failures, "pass": bool(cases) and not failures}
    if not args.brief:
        report["observations"] = {name: actual for name, _, actual in cases}
    print(json.dumps(report, indent=2))
    return int(not report["pass"])


if __name__ == "__main__":
    sys.exit(main())
