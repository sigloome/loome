# Page and API speed evidence

Apply with [tests.md](tests.md) to each work item and again to the integrated iteration. The executor owns measurements. The independent reviewer checks the inventory against the request, design, routes, changes and network traces, then scores every applicable row. Keep one linked matrix in the coverage table. Retain commands, raw timing samples and sanitized traces outside source control.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| SP-1 | Inventory every in-scope Web, native App and mini-program page/state and every API operation it uses or the change affects, including API-only work. Split by platform, entry, scenario and relevant data size. Record absent surfaces and individual exclusions with reasons. Set budgets before measuring, citing a project SLO, agreed target or comparable baseline and justified tolerance. Without a defensible budget report unassessed. | Plan and scope changes | Must-fix |
| SP-2 | Measure on the actual path. Time navigation, launch or user action until meaningful data is visible and the primary action works. Verify the action. For APIs time request through full response and validate status and payload. Correlate the waterfall, including fan-out, retries and cache hits. Skeleton, first paint, a mock, unit test, build, screenshot or server-only duration cannot prove end-to-end speed. | Development, integration and regression | Must-fix |
| SP-3 | Record build/commit, environment, browser/runtime, device or labeled simulator, network, dataset size, concurrency, clock, cache reset and warm-up recipe. Repeat cold and warm separately. Show n, median, p95, max, errors and timeouts per stratum. Justify sample size and disclose uncertainty. Small samples are smoke evidence only if the tail is unreliable. Never pool modes or discard failed attempts. | Every run | Must-fix |
| SP-4 | On a breach or reported slowdown reproduce red first. Trace client work, request dependencies, network, service and data access as relevant. Identify the cause, optimize within authorization and keep a regression check. Re-run with the same scenario, boundary, budgets, conditions and sampling plan. Show before/after and delta, verify correctness and affected neighbors. A remaining breach or incomparable run stays open. | Feedback, fixes and retests | Must-fix |
| SP-5 | Recheck on the exact build under review, at test acceptance (human or agent) and on authorized release smoke paths. Cite version, run IDs, matrix and proof. Report each gap with reason, owner and retry condition. A missing device, environment, permission or safe dataset means unmeasured. Do not repeat unsafe writes, create load or deploy without authorization. | Review and delivery | Must-fix |

Score each applicable clause pass or fail with proof. A justified N/A excludes only that scope. Any gap, missing proof or failure prevents speed sign-off. Keep independent work moving. Existing stage checks and acceptance authority stay unchanged.

## Recompute the matrix

Run `python3 -B <loome>/core/skills/development-workflow/scripts/check_speed.py --evidence <speed.json>` for each build. Attach its JSON output to the test record. It checks declared scope, sample arithmetic and comparability. Inspect the actual traces for completeness, authenticity, sufficiency, extra budget metrics and attribution. A script PASS alone cannot establish these.

Illustrative schema only, with tiny samples and fictional limits (milliseconds). Use separate keys prefixed `web:`, `app:`, `mini:` (metric `usable`) or `api:` (metric `response`). Each key in the planned scope needs a row.

```json
{
  "scope": ["web:detail", "api:GET /detail"],
  "rows": {
    "web:detail": {
      "status": "measured", "metric": "usable", "boundary": "tap to enabled edit with data",
      "p95_limit_ms": {"cold": 1200, "warm": 600}, "basis": "example plan §2",
      "current": {
        "real": true, "version": "build-B", "conditions": "runbook §3",
        "trace": "B.trace", "cold": [870, 940], "warm": [385, 412], "errors": 0, "timeouts": 0
      }
    },
    "api:GET /detail": {"status": "missing", "reason": "test service down"}
  }
}
```

This example blocks. Use unique JSON keys. Each array holds repeated positive durations of successful requests or navigations. Keep the successful sample target constant. Count additional failed attempts separately as nonnegative integers in `errors` (excluding timeouts) and `timeouts`. Retain the breakdown by mode in the trace. Both counters must be zero on the current run. Baseline failures remain visible alongside the red p95. p95 uses nearest rank. For a slowdown set `slow_fix: true`, include a `before` run shaped like `current` plus `cause`, `change` and `regression` proof on the row. Use a stable conditions reference covering the full recipe. Use `{"status":"na","reason":"…"}` only for a genuinely excluded target, or empty scope and rows with `no_scope_reason` for work such as a documentation-only change. A warm cache that skips an API call gives no API latency sample. Measure the real operation separately.
