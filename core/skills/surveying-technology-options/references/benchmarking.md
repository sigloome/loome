# Benchmarking essentials

Based on Brendan Gregg's [active benchmarking](https://www.brendangregg.com/activebenchmarking.html) and [benchmarking checklist](https://www.brendangregg.com/blog/2018-06-30/benchmarking-checklist.html): while measuring, work out what is limiting the number, rather than running and copying the result.

## Before measuring

1. **What to measure is decided by the scenario.** Model test cases on real usage scenarios (the scale of competitors or existing features can serve as a reference), then scale up one step to see the trend. Metrics correspond to the desired items, for example size, first presentation, update, abnormal input, cold start.
2. **The same test code.** All candidates and the hand-written baseline share the same business code, data and timing code, changing only the layer being compared; when size is to be measured, build each candidate separately.
3. **Validate the timer first.** Run the baseline once, confirm that the timing end point really is "the user sees the result", and measure the timing method's own fixed overhead. Once a fixed overhead is found, either change the method or state it in the results.
4. **Integrate the recommended way.** First check the candidate's documentation or source to confirm the recommended integration. When it is uncertain whether the integration took effect, add a counter to the test that tells the two apart directly.

## While measuring

- Run each item several times within one round, report the median and the worst value, and keep each run's raw value.
- Measure cold start and warm run separately; measure with cache and without cache separately.
- When a number is abnormal (much better or worse than expected), find the cause before recording it: whether it errored, whether it actually executed, whether it hit another limit.
- Record the environment: device or simulator model, OS and runtime versions, candidate version, build mode, date.

## Environment

- Report simulator, desktop and real device separately; they do not substitute for one another. Simulator results are used only for relative comparison, and say so.
- Behaviours such as network, cache and script execution speed may differ between simulator and real device; items that affect the conclusion must be verified on a real device, otherwise put them in the to-do list.

## How to write results

`benchmark.md` has one section per round, appended by date:

1. Problem and method (page scale, timing start and end points, number of runs).
2. Environment.
3. Result table: one column for the baseline, one for each candidate; results from different environments go in separate tables.
4. The cause of each difference ("the difference is in rebuilding nodes, not in computation"); write "not found" when the cause is unknown.
5. Limits and unverified items.
6. Reproduction steps: build and run commands, paths of scripts and raw result files.

When a new round overturns old numbers, mark the opening of the old section "numbers in this section are superseded by <section>" and keep the old numbers.

## Keeping the code

- Make the test code a small project that builds and runs on its own, and put it with the build scripts and raw result files in the survey directory's `bench/`, with code comments in English. When it can only run inside a business repository, put it at a non-tracked place in that repository or on a separate branch, and record the repository, path and commit in `benchmark.md`.
- Replace app IDs, accounts and internal domains in the code with placeholders; credentials are not committed.
- Do not put third-party or competitor code in.
- The reproduction steps must let someone who did not take part rerun them; adding a candidate should need only one adapter file.
