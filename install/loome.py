#!/usr/bin/env python3
"""loome command line: install, uninstall, doctor, state-root.

Run from a loome source checkout to install:
    python3 install/loome.py install --target <repo>
Run inside a target repository to check it:
    python3 .loome/install/loome.py doctor
"""

from __future__ import annotations

import sys

# Keep __pycache__ out of .loome/ so doctor does not see stray files.
sys.dont_write_bytecode = True

import argparse  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))

from loome_install import doctor, installer  # noqa: E402
from loome_install.common import LoomeError, repo_root, resolve_state_root  # noqa: E402

SOURCE_ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="loome")
    sub = parser.add_subparsers(dest="command", required=True)

    for name, help_ in (("install", "install or upgrade loome into a repository"),
                        ("uninstall", "remove what the install ledger records")):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--target", required=True, help="target repository root")
        p.add_argument("--skip-conflicts", action="store_true",
                       help="apply what is safe and leave conflicting items in place")
        p.add_argument("--dry-run", action="store_true", help="show the plan only")

    p = sub.add_parser("doctor", help="check an installed repository")
    p.add_argument("--target", default=".", help="repository to check (default: cwd)")
    p.add_argument("--quiet", action="store_true", help="print only problems")

    p = sub.add_parser("state-root", help="print the resolved state root")
    p.add_argument("--target", default=".")

    args = parser.parse_args(argv)
    out = sys.stdout
    try:
        target = repo_root(Path(args.target))
        if args.command in ("install", "uninstall"):
            if Path(args.target).resolve() != target:
                raise LoomeError(f"--target must be the repository root ({target})")
            return installer.run(
                SOURCE_ROOT, target,
                skip_conflicts=args.skip_conflicts,
                dry_run=args.dry_run,
                uninstall=args.command == "uninstall",
                out=out,
            )
        if args.command == "doctor":
            problems, warnings = doctor.diagnose(target)
            for w in warnings:
                print(f"WARN    {w}", file=out)
            for prob in problems:
                print(f"PROBLEM {prob}", file=sys.stderr if args.quiet else out)
            if problems:
                print(f"loome doctor: {len(problems)} problem(s)",
                      file=sys.stderr if args.quiet else out)
                return doctor.EXIT_PROBLEMS
            if not args.quiet:
                print("loome doctor: ok", file=out)
            return doctor.EXIT_OK
        if args.command == "state-root":
            root, origin = resolve_state_root(target)
            print(f"{root}\t({origin})", file=out)
            return 0
    except LoomeError as exc:
        print(f"loome: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
