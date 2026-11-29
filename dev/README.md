# dev

loome's own development tools and tests; never installed into a target repository.

Put here: tests (`tests/`), development helper scripts, evaluation config (`bench/stubs/`: connector stub fixtures for the benchmark）。

`loome-project.json` is loome's own test config for the delivery workflow (`delivery.tests.loome`): `python3 -B core/delivery-workflow/delivery.py --config dev/loome-project.json test select --repo loome --item <alias>`.

Not here: anything a target repository needs at runtime (by nature it goes in `core/`, `profiles/`, `practices/`, `install/` or `adapters/`).

Before merging into `main`, run `sh dev/check.sh` (the full test suite; it must print PASS; see the root `AGENTS.md`).

Run the tests:

```bash
python3 -m unittest discover -s dev/tests -v
```
