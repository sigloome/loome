# dev

loome's own development tools and tests; never installed into a target repository.

Put here: tests (`tests/`), development helper scripts, evaluation config (`bench/stubs/`: connector stub fixtures for the benchmark）。

`loome-project.json` is loome's own test config for the delivery workflow (`delivery.tests.loome`): `python3 -B core/delivery-workflow/delivery.py --config dev/loome-project.json test select --repo loome --item <alias>`.

Not here: anything a target repository needs at runtime (by nature it goes in `core/`, `profiles/`, `practices/`, `install/` or `adapters/`).

Before merging into `main`, run `sh dev/check.sh --changed` (diff-scoped parallel test suite; auto-escalates to the full suite on unmapped or global changes, and must print `PASS`; see the root `AGENTS.md`). The full suite (`sh dev/check.sh --full`) runs on a daily schedule (configured in `dev/loome-project.json`, `full_suite: "scheduled"`, `schedule: "daily"`).

## Behavior regressions

When a change touches the router, skills, test policy or review path, include both checks below in design, red/green development and independent review. Keep counterexamples when fixing a miss. Follow [TA-10 through TA-12](../core/delivery-workflow/docs/test-coverage-rubric.md) and repeat affected rule-text benchmarks after edits.

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| HB-1 | [SP-1..5](../core/delivery-workflow/docs/speed-rubric.md) reaches planning, implementation, integration, feedback, review and acceptance. Verify per-page and API coverage, cold/warm clocks, tail limits, trace quality and comparable optimization evidence. Exercise passing, slow, missing, simulated and genuinely excluded targets. | Harness changes affecting verification | Must-fix |
| HB-2 | [IS-1..4](../core/rules/delegation.md#interactive-sessions) reaches startup and compaction. Exercise quick answers, HITL, long work and small test-found fixes. Check a worker owns its assignment, the interactive turn returns without waiting, and missing capacity or permission never becomes an inline repair. | Session and dispatch changes | Must-fix |

Run `python3 -B dev/bench/interactive_speed/run_bench.py` and the item tests in `dev/tests/test_interactive_speed.py`. Each synthetic case runs once and must match its reference verdict or first failing clause. Score controls separately, with zero false positives or missed defects. Speed cases run the shipped checker. Session cases replay structured observations in `sessions.json` against the scorer. A quick reply is direct, a fix needs an asynchronous handle and a returned turn, a worker must execute, and a blocked handoff needs a reason and resume condition.

For a live, quota-consuming rule check use `python3 -B dev/bench/interactive_speed/run_bench.py --run --out <new-file.json>` with the authorized model. Regrade offline with `--results <file.json>`. Each [blind probe](bench/interactive_speed/probes.json) presents only the current rules and proposed action. Both samples must match the reference side on every case. Missing, extra, wrong or stale responses fail. Preserve the response file with the run evidence. The blind probe tests decisions, not actual host scheduling.

The 2026-12-16 snapshots use two independent Codex reviewers per source with separately shuffled, blinded batches. Router-only reviewers saw the two existing gate tasks. Full-rule reviewers also saw the interactive and speed cases. The original scorers and sample counts apply. These are batched reviewer responses, separate from the default one-prompt-per-process CLI protocol. Do not compare model performance across those protocols.

Offline passes establish the evidence contract only. A second reviewer checks the labels and inspects actual traces against the rubrics, including mixed requests, platform constraints, proof quality and any unmeasured surfaces. Record the tested build, source, run IDs, failures and unavailable live probes separately. Never count a fixture as application timing or a real worker launch. Private project snapshots for the A/B suite stay outside this repo.

Run the tests:

```bash
sh dev/check.sh --changed          # diff-scoped parallel suite (pre-merge)
sh dev/check.sh --full             # full parallel suite (daily / manual)
sh dev/check.sh --full --jobs 4    # override parallel worker count
python3 -B dev/run_tests.py --changed --dry-run
python3 -B core/delivery-workflow/delivery.py --config dev/loome-project.json test trigger --repo loome
```
