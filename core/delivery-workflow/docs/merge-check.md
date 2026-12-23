# Local hard check before merge (`checks verify`)

Implements `docs/design/automatic-feedback-chain.md` §8. The merge check runs locally before merging into or pushing to a main branch; it is added to a business repo's CI only when the user explicitly asks or the repo already has CI that can run it.

## MC rubric (`delivery.py checks verify --diff <base>`)

| ID | Check: passes when | When | Level |
| --- | --- | --- | --- |
| MC-1 | Every `active` check selected for the diff whose effective mode is `enforce` has a passing result in this change: `guard` passed at HEAD; `rubric` has an independent review verdict at HEAD (a `verify: agent` verdict carries `--proof` evidence recorded for HEAD; a `verify: manual` rubric needs the person's verdict stored with `--approval-words`, and caller-supplied results never pass it); `test` passes at HEAD and (under `merge_check: enforce` only) has a passing clean `testrun` record at HEAD (red-then-green for a bug) | M | Must-fix |
| MC-2 | No `must-fix` finding from an enforced check is open, unless a `decided` decision recorded for this change waives it with a non-empty reason | M | Must-fix |
| MC-3 | `unmapped` changed source paths are listed and handled per SEL-7 | M | Must-fix |
| MC-4 | `suspect` checks and checks on probation (per-check mode lowered below `checks` stage) are listed and never block | M | Must-fix |
| MC-5 | The verdict, selected checks and results are written to the item's gate evidence (`evidence.checks` key) when `--evidence` is passed | M | Must-fix |
| MC-6 | With `checks: enforce` and `merge_check: enforce`: each in-force decision created after `since`, and each acceptance criterion of an item created after `since`, whose scopes meet the diff has an `active` check or a recorded `no_check_reason`, a `manual` with a stated reason, or `verify: agent` with evidence | M | Must-fix |

Modes:
- `off`: skipped; writes nothing and prints nothing (PS-1).
- `observe`: evaluates checks and records `verdict: "would_block"`, `blocked: false` (exit 0).
- `suggest`: evaluates checks and lists violations for the final report, `blocked: false` (exit 0).
- `enforce`: blocks merge/push (`verdict: "fail"`, `blocked: true`, exit 1) on any violation for work started on or after `since`; older work is downgraded to `suggest`.

## Where it runs

1. **Driver (all hosts):** `development-workflow` and `following-development-process` run `python3 -B <loome>/core/delivery-workflow/delivery.py checks verify --repo <repo> --diff <base>` before merging to a main branch when `merge_check` is enabled.
2. **Accelerator (hooks):**
   - `core/hooks/commit_gate.py` inspects `git merge` into a main branch and `git push` to a main branch and blocks when `merge_check` is `enforce` and `checks verify` fails.
   - Repo-level installs include `adapters/git/hooks/pre-push` (via `core.hooksPath`), which runs the same check before pushing to a main branch when `merge_check` is `enforce`.
3. **Backstop:** `delivery.py feedback reconcile` flags any work item that reached `merged` without a passing `evidence.checks` verdict under `merge_check: enforce`.
4. **CI (opt-in only):** add a CI job only on explicit user request or into an existing pipeline.

## Opt-in CI job templates (documentation only)

Do **not** commit these into a business repository automatically. Use them only when the team opts into CI enforcement.

### GitLab CI

```yaml
loome-merge-check:
  stage: test
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
  script:
    - python3 -B .loome/core/delivery-workflow/delivery.py checks verify
        --repo "$LOOME_REPO_NAME"
        --diff "origin/${CI_MERGE_REQUEST_TARGET_BRANCH_NAME:-main}"
```

### GitHub Actions

```yaml
name: loome-merge-check
on:
  pull_request:
    branches: [main, master]
jobs:
  merge-check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - name: Run loome checks verify
        run: >
          python3 -B .loome/core/delivery-workflow/delivery.py checks verify
          --repo "${{ github.event.repository.name }}"
          --diff "origin/${{ github.base_ref }}"
```
