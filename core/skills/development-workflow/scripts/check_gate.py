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
import data as data_mod  # noqa: E402
import gates  # noqa: E402
import testing  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--evidence", required=True)
    parser.add_argument("--phase")
    parser.add_argument("--work-item",
                        help="work item reference for pre-release gate checks (default: evidence requirement_id)")
    parser.add_argument("--checks",
                        help="optional path to release-checks.json (default: sibling next to --evidence)")
    parser.add_argument("--commit-time", action="store_true",
                        help="the commit hook's mode: a test run in the branch's history counts")
    parser.add_argument("--root", action="append",
                        help="checkout of the repository the tests ran in (or `<repo>=<checkout>`, repeatable): "
                             "compared with the run; its project config is used when the working directory has none")
    args = parser.parse_args(argv)
    pre_warns = []
    try:
        if args.work_item is not None and gates.valid_work_item_ref(args.work_item) is None:
            raise gates.GateError("usage", f"invalid --work-item reference: {args.work_item!r}")
        runs = testing.RunLookup.open(cwd=gates.parse_roots(args.root)[0], no_sync=True)
        ok, message, phase = gates.check(
            args.evidence, args.phase, resolve=acceptance.resolver(),
            runs=runs, fresh="ancestor" if args.commit_time else "strict", here=args.root,
        )
        if ok and phase in gates.PRE_RELEASE_PHASES:
            db = data_mod.Data(no_sync=True)
            _, pre_warns = gates.evaluate_pre_release_gate(
                db, args.evidence, phase, work_item=args.work_item,
            )
            if phase in gates.PRE_RELEASE_BLOCK_PHASES:
                _, rc_warns = gates.evaluate_release_checks_gate(
                    args.evidence, phase, checks_path=args.checks, db=db,
                )
                pre_warns.extend(rc_warns)
    except gates.GateError as exc:
        msg = str(exc)
        ok, message = False, msg if msg.startswith("BLOCK") else f"BLOCK: {msg}"
        for w in exc.extra.get("warnings") or []:
            if w not in pre_warns:
                pre_warns.append(w)
    except Exception as exc:  # noqa: BLE001 - the hook lets a crashed checker pass, so say BLOCK instead
        ok, message = False, f"BLOCK: the gate could not be judged ({type(exc).__name__}: {exc})"
    print(message)
    for w in pre_warns:
        print(w, file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
