#!/usr/bin/env python3
"""loome command line: install, uninstall, doctor, state-root, and the launch
helpers secret-exec / secret-headers that host configs call to deliver
secrets at start-up (see loome_install/secrets.py).

Install scopes: user (default, ~/.loome/, serves every repo) or repo
(--repo <root>, <root>/.loome/). Inside a repo that has a repo install, that
install is the one in use; elsewhere the user install is.

From a loome source checkout:
    python3 install/loome.py install              # user install
    python3 install/loome.py install --repo <root>
From anywhere, with an installed copy:
    python3 ~/.loome/install/loome.py doctor
"""

from __future__ import annotations

import sys

# Keep __pycache__ out of the install root so doctor does not see stray files.
sys.dont_write_bytecode = True

import argparse  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))

from loome_install import doctor, installer, secrets  # noqa: E402
from loome_install.common import (  # noqa: E402
    LoomeError,
    active_scope,
    repo_root,
    repo_scope,
    resolve_state_root,
    user_scope,
)

SOURCE_ROOT = Path(__file__).resolve().parent.parent


def _scope_args(p) -> None:
    g = p.add_mutually_exclusive_group()
    g.add_argument("--user", action="store_true", help="the user-level install (~/.loome/)")
    g.add_argument("--repo", metavar="ROOT", help="the repo install at ROOT/.loome/")


def _pick_scope(args, default_active: bool):
    if args.repo:
        root = repo_root(Path(args.repo))
        if Path(args.repo).resolve() != root:
            raise LoomeError(f"--repo must be the repository root ({root})")
        return repo_scope(root)
    if args.user or not default_active:
        return user_scope()
    scope = active_scope(Path.cwd())
    if scope is None:
        raise LoomeError("no loome install in use here (no repo or user install ledger)")
    return scope


def _launch_helper(argv: list[str]) -> int | None:
    """secret-exec / secret-headers: parsed by hand so the wrapped command passes through."""
    if not argv or argv[0] not in ("secret-exec", "secret-headers"):
        return None
    name, rest = argv[0], argv[1:]
    names, envs, bearer, headers, command, cwd = [], [], [], [], [], []
    i = 0
    while i < len(rest):
        arg = rest[i]
        if name == "secret-exec" and arg == "--":
            command = rest[i + 1:]
            break
        flags = {"secret-exec": {"--env": envs, "--cwd": cwd},
                 "secret-headers": {"--bearer": bearer, "--header": headers}}[name]
        if arg in flags and i + 1 < len(rest):
            flags[arg].append(rest[i + 1])
            i += 2
        elif name == "secret-exec" and not arg.startswith("-"):
            names.append(arg)
            i += 1
        else:
            usage = ("secret-exec [NAME ...] [--env VAR=NAME ...] [--cwd DIR] -- COMMAND [ARGS...]"
                     if name == "secret-exec" else
                     "secret-headers [--bearer NAME] [--header Header=NAME ...]")
            print(f"usage: loome {usage}", file=sys.stderr)
            return 2
    if name == "secret-exec":
        return secrets.secret_exec(SOURCE_ROOT, names, envs, command, cwd[-1] if cwd else None)
    return secrets.secret_headers(SOURCE_ROOT, bearer, headers)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    helper = _launch_helper(argv)
    if helper is not None:
        return helper
    parser = argparse.ArgumentParser(prog="loome")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_ in (("install", "install or upgrade loome (default: user level)"),
                        ("uninstall", "remove an install and its host pointers")):
        p = sub.add_parser(name, help=help_)
        _scope_args(p)
        p.add_argument("--skip-conflicts", action="store_true",
                       help="apply what is safe and leave conflicting items in place")
        p.add_argument("--dry-run", action="store_true", help="show the plan only")
    for name, help_ in (("doctor", "check the install in use (or the one named)"),
                        ("state-root", "print the state root of the install in use")):
        p = sub.add_parser(name, help=help_)
        _scope_args(p)
        if name == "doctor":
            p.add_argument("--quiet", action="store_true", help="print only problems")

    args = parser.parse_args(argv)
    out = sys.stdout
    try:
        if args.command in ("install", "uninstall"):
            scope = _pick_scope(args, default_active=False)
            return installer.run(SOURCE_ROOT, scope, skip_conflicts=args.skip_conflicts,
                                 dry_run=args.dry_run, uninstall=args.command == "uninstall",
                                 out=out)
        scope = _pick_scope(args, default_active=True)
        if args.command == "state-root":
            root, origin = resolve_state_root(scope)
            print(f"{root}\t({origin}; {scope.kind} install)", file=out)
            return 0
        problems, warnings = doctor.diagnose(scope)
        err = sys.stderr if args.quiet else out
        if not args.quiet:
            print(f"loome doctor: {scope.label()}", file=out)
            for w in warnings:
                print(f"WARN    {w}", file=out)
        for prob in problems:
            print(f"PROBLEM {prob}", file=err)
        if problems:
            print(f"loome doctor: {len(problems)} problem(s)", file=err)
            return doctor.EXIT_PROBLEMS
        if not args.quiet:
            print("loome doctor: ok", file=out)
        return doctor.EXIT_OK
    except LoomeError as exc:
        print(f"loome: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
