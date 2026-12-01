# dev

loome's own development tools and tests; never installed into a target repository.

Put here: tests (`tests/`), development helper scripts, evaluation config (`bench/stubs/`: connector stub fixtures for the benchmark）。

`loome-project.json` is loome's own test config for the delivery workflow (`delivery.tests.loome`): `python3 -B core/delivery-workflow/delivery.py --config dev/loome-project.json test select --repo loome --item <alias>`.

Not here: anything a target repository needs at runtime (by nature it goes in `core/`, `profiles/`, `practices/`, `install/` or `adapters/`).

Before merging into `main`, run `sh dev/check.sh --changed` (diff-scoped parallel test suite; auto-escalates to the full suite on unmapped or global changes, and must print `PASS`; see the root `AGENTS.md`). The full suite (`sh dev/check.sh --full`) runs on a daily schedule (configured in `dev/loome-project.json`, `full_suite: "scheduled"`, `schedule: "daily"`).

Run the tests:

```bash
sh dev/check.sh --changed          # diff-scoped parallel suite (pre-merge)
sh dev/check.sh --full             # full parallel suite (daily / manual)
sh dev/check.sh --full --jobs 4    # override parallel worker count
python3 -B dev/run_tests.py --changed --dry-run
python3 -B core/delivery-workflow/delivery.py --config dev/loome-project.json test trigger --repo loome
```
