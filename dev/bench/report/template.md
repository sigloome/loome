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

Computed on tasks present in both arms. Success differences are in percentage points.

{{paired}}

## Regressions

{{regressions}}

### Unstable tasks

{{unstable}}

## Environment errors

{{env_errors}}

## Recommendation

{{recommendation}}
