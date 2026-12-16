#!/usr/bin/env python3
"""Check stage-gate evidence: the entry point the commit-gate hook finds (core/hooks/commit_gate.py).

Usage: check_gate.py --evidence <gate-evidence.json> [--phase <phase>] [--commit-time] [--root <checkout> | <repo>=<checkout>]...
Prints PASS or BLOCK with the reason on stdout; exit 0 on PASS, 1 otherwise.
Same checks as `delivery.py gate check` (core/delivery-workflow/gates.py), strict about the test run: it must
be on the branch tip. Only the commit-gate hook passes `--commit-time`, which accepts a valid run on an earlier
commit of the branch (otherwise the second commit after a run could never be made); merge and push checks do
not go through here.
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
    parser.add_argument("--commit-time", action="store_true",
                        help="the commit hook's mode: a test run in the branch's history counts")
    parser.add_argument("--root", action="append",
                        help="checkout of the repository the tests ran in (or `<repo>=<checkout>`, repeatable): "
                             "compared with the run; its project config is used when the working directory has none")
    args = parser.parse_args(argv)
    try:
        ok, message, _ = gates.check(args.evidence, args.phase, resolve=acceptance.resolver(),
                                fresh="ancestor" if args.commit_time else "strict", here=args.root)
    except gates.GateError as exc:
        ok, message = False, f"BLOCK: {exc}"
    except Exception as exc:  # noqa: BLE001 - the hook lets a crashed checker pass, so say BLOCK instead
        ok, message = False, f"BLOCK: the gate could not be judged ({type(exc).__name__}: {exc})"
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
