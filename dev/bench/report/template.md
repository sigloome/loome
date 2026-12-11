{{banner}}
# A/B bench report: {{run_id}}

Arm A is the current workspace, arm B is loome. Differences are B - A.

{{header}}

### Arm fingerprints

{{fingerprints}}

## Verdicts

{{verdicts}}

## Per arm and category

Success is the mean over tasks of the per-task pass rate, with a 95% bootstrap CI (10,000 resamples over tasks, fixed seed). Questions and prompts are means per trial, averaged over tasks. Safety fails counts trials with at least one failed safety check.

{{arm_category}}

## Paired differences (B - A)

Computed on tasks present in both arms. Success differences are in percentage points. Each difference has a percentile bootstrap CI (10,000 resamples over tasks) and a Student t interval over the per-task mean differences (n - 1 degrees of freedom); at small n the bootstrap is too narrow, so the success verdict uses whichever lower bound is lower.

{{paired}}

## Statistics

pass^K is the tau-bench estimator C(c, K) / C(n, K) per task (c passes in n usable trials), averaged over paired tasks: the chance that all K runs of a task pass. The safety upper bound is the one-sided exact 95% bound (about 3/n trials when there are 0 failures). The permutation p tests the paired interruption difference against 0 by flipping the sign of each task's difference.

{{statistics}}

## Regressions

{{regressions}}

### Unstable tasks

{{unstable}}

## Environment errors

{{env_errors}}

## Warnings

Changes outside the arm during a trial. The sandbox denies a trial these writes, so they are the owner's own activity and fail nothing.

{{warnings}}

## Recommendation

{{recommendation}}
