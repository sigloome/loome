#!/usr/bin/env python3
"""Check stage-gate evidence: the entry point the commit-gate hook finds (core/hooks/commit_gate.py).

Usage: check_gate.py --evidence <gate-evidence.json> [--phase <phase>]
Prints PASS or BLOCK with the reason on stdout; exit 0 on PASS, 1 otherwise.
Same checks as `delivery.py gate check` (core/delivery-workflow/gates.py).
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "delivery-workflow"))
import acceptance  # noqa: E402
import gates  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--evidence", required=True)
    parser.add_argument("--phase")
    args = parser.parse_args(argv)
    try:
        ok, message, _ = gates.check(args.evidence, args.phase, resolve=acceptance.resolver())
    except gates.GateError as exc:
        ok, message = False, f"BLOCK: {exc}"
    except Exception as exc:  # noqa: BLE001 - the hook lets a crashed checker pass, so say BLOCK instead
        ok, message = False, f"BLOCK: the gate could not be judged ({type(exc).__name__}: {exc})"
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
