#!/usr/bin/env python3
"""loome command line: install, uninstall, doctor, state-root, restore, init (set up or
recover a whole environment in one command), fingerprint, retention, ext (the user's own extensions), and the launch helpers host configs call:
secret-exec / secret-headers deliver secrets at start-up (loome_install/
secrets.py), stub-mcp stands in for a connector (loome_install/stub_mcp.py),
retention-clean is the git clean filter (loome_install/retention.py),
ext-hook runs a user's own hook unless it is off here (loome_install/extensions.py).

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
import json  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))

SOURCE_ROOT = Path(__file__).resolve().parent.parent


def _launch_helper(argv: list[str]) -> int | None:
    """secret-exec / secret-headers: parsed by hand so the wrapped command passes through."""
    if not argv or argv[0] not in ("secret-exec", "secret-headers"):
        return None
    from loome_install import secrets  # noqa: PLC0415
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


if __name__ == "__main__" and sys.argv[1:2] in (["secret-exec"], ["secret-headers"]):
    # Exit before importing the rest of loome_install (which pulls in tomllib via pointers),
    # so secret-exec / secret-headers work even under macOS /usr/bin/python3 (3.9).
    sys.exit(_launch_helper(sys.argv[1:]))

from loome_install import (  # noqa: E402
    status,
    config_commit,
    doctor,
    ext_cli,
    extensions,
    fingerprint,
    init,
    installer,
    layout_migrate,
    migrate,
    plugins_cli,
    repos,
    restore,
    retention,
    secrets,
    stub_mcp,
    sync,
)
from loome_install.common import (  # noqa: E402
    LoomeError,
    active_scope,
    repo_root,
    repo_scope,
    resolve_state_root,
    user_scope,
)


def _scope_args(p) -> None:
    g = p.add_mutually_exclusive_group()
    g.add_argument("--user", action="store_true", help="the user-level install (~/.loome/)")
    g.add_argument("--repo", metavar="ROOT", help="the repo install at ROOT/.loome/")


def _merge_args(p) -> None:
    p.add_argument("--strategy", choices=("mine", "theirs", "merge"),
                   help="when a config file in the target already differs: settle each conflict "
                        "with this machine's value (mine), the repo's (theirs), or both (merge); "
                        "without it a terminal asks, and a run without one stops at a conflict")
    p.add_argument("--replace", action="store_true",
                   help="make such a file exactly this machine's (drops the repo's other items)")


def _merge(args, out):
    """The confmerge choice the flags (or, at a terminal, the user) make."""
    from loome_install import confmerge, migrate as _m  # noqa: PLC0415
    choose = None if (args.strategy or args.replace) else confmerge.ask_tty(out)
    return _m.Merge(args.strategy, args.replace, choose)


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


# Without --all, doctor lists a long result as at most this many problems of each kind (for
# pointers, of each kind and target), so its
# output needs no `head` or `tail` and a rare problem is never hidden behind a common one.
DOCTOR_FULL_UP_TO = 25
DOCTOR_PER_KIND = 5


def _shorten(problems: list[str]) -> list[str]:
    if len(problems) <= DOCTOR_FULL_UP_TO:
        return problems
    seen: dict[str, int] = {}
    out = []
    for prob in problems:
        group = status.kind_of(prob)
        if group.startswith("pointer "):  # a missing git config differs from a missing allow rule
            group += " " + (prob.partition(": ")[2].split() or [""])[0]
        seen[group] = seen.get(group, 0) + 1
        if seen[group] <= DOCTOR_PER_KIND:
            out.append(prob)
    return out


def _retention_problems() -> list[str]:
    """Retention problems of the repo around the cwd, when loome manages it (see restore.managed_clone)."""
    try:
        root = repo_root(Path.cwd())
    except LoomeError:
        return []
    try:
        found = restore.retention_problems(SOURCE_ROOT, user_scope(), root)
    except LoomeError as exc:  # e.g. a broken person profile: one problem, not a crash
        return [f"retention {root}: cannot check ({exc})"]
    return [f"retention {root}: {p}" for p in found or []]


def _status(scope, out) -> int:
    """status with the facts that need this launcher: doctor's checks and the cwd's repo.

    status is allowed without a prompt and runs first in a fresh clone, so it must not run
    anything a repo brings along: it skips health for a foreign repo install and checks
    retention only in restored clones (doctor also skips unverified foreign adapter code
    and runs git with safe config flags).
    """
    try:
        root = repo_root(Path.cwd())
    except LoomeError:
        root = None
    retention, retention_note = None, None
    if root is not None:
        if str(root) in status.restored_clones(user_scope()):
            try:
                retention = restore.retention_problems(SOURCE_ROOT, user_scope(), root)
            except Exception as exc:  # noqa: BLE001
                retention = [f"cannot check ({exc})"]
        else:
            retention_note = "not checked (only restored clones are checked here)"
    if scope.kind == "repo" and scope.root.resolve() != SOURCE_ROOT.resolve():
        health = (None, "skipped for foreign repo installs; run `doctor` to inspect it safely")
        warned = 0
    else:
        try:
            problems, warnings = doctor.diagnose(scope, trusted_root=SOURCE_ROOT)
            problems += [f"retention {root}: {p}" for p in retention or []]
            health, warned = (problems, ""), len(warnings)
        except Exception as exc:  # noqa: BLE001 - status must still print when a check cannot run
            health, warned = (None, str(exc)), 0
    return status.run(scope, out, health, repo=root, retention=retention,
                      retention_note=retention_note, warnings=warned)


def _secret_value(args) -> str:
    """The value from the source the flags name, or a hidden prompt (never echoed)."""
    import getpass  # noqa: PLC0415
    import os  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    if args.from_env:
        if args.from_env not in os.environ:
            raise secrets.SecretError(f"--from-env {args.from_env}: not set in this environment")
        return os.environ[args.from_env]
    if args.stdin:
        value = sys.stdin.read()
        return value[:-1] if value.endswith("\n") else value
    if args.words:
        # The command's stderr and prompts reach the user; its output is the value, never shown.
        proc = subprocess.run(args.words, stdout=subprocess.PIPE, text=True)
        if proc.returncode != 0:
            raise secrets.SecretError(f"{args.words[0]} exited {proc.returncode}; nothing written")
        return proc.stdout[:-1] if proc.stdout.endswith("\n") else proc.stdout
    no_tty = secrets.SecretError("no terminal to ask on: pass --from-env VAR, --stdin, or "
                                 "-- COMMAND (a password manager)")
    if not sys.stdin.isatty():
        raise no_tty
    try:
        tty = open("/dev/tty", "r+")  # noqa: SIM115 - getpass needs the terminal itself
    except OSError:
        raise no_tty from None
    with tty:
        return getpass.getpass(f"value for {args.name} (not shown): ", stream=tty)


def _secret(args, out) -> int:
    root = user_scope().root
    try:
        if args.action == "set":
            if not args.name:
                raise LoomeError("secret set needs a NAME")
            path = secrets.dotenv_path(root)
            new = secrets.set_secret(path, args.name, _secret_value(args))
            print(f"loome secret: {args.name} {'added to' if new else 'updated in'} {path} "
                  "(the value is not shown)", file=out)
            return 0
        names = ([args.name] if args.name else []) + list(args.words)
        names = names or doctor.needed_secret_names(user_scope())
        if not names:
            print("loome secret: the connectors in use need no secrets", file=out)
            return 0
        found = secrets.status(root, names)
        for name in sorted(found):
            print(f"{found[name]:8} {name}", file=out)
        return 0 if all(v == "set" for v in found.values()) else 1
    except secrets.SecretError as exc:
        print(f"loome secret: {exc}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    helper = _launch_helper(argv)
    if helper is not None:
        return helper
    if argv and argv[0] == "ext-hook":
        # Host hook entry for a user's own hook: stdin is the host's hook JSON.
        if len(argv) != 2:
            print("usage: loome ext-hook NAME", file=sys.stderr)
            return 2
        return extensions.run_hook(SOURCE_ROOT, argv[1], sys.stdin.buffer.read())
    if argv and argv[0] == "decisions":
        # Forward to core/decisions/loome_decisions.py so `loome decisions --help` and subcommands pass through.
        decisions_dir = SOURCE_ROOT / "core" / "decisions"
        sys.path.insert(0, str(decisions_dir))
        import loome_decisions  # noqa: PLC0415
        return loome_decisions.main(argv[1:])
    if argv and argv[0] == "retention-clean":
        # git runs this as `<cmd> %f` with the staged content on stdin; use raw UTF-8 bytes so CRLF stays intact.
        path = argv[1] if len(argv) > 1 else ""
        raw_in = sys.stdin.buffer.read().decode("utf-8", errors="surrogateescape")
        sys.stdout.buffer.write(retention.clean(raw_in, path).encode("utf-8", errors="surrogateescape"))
        return 0
    parser = argparse.ArgumentParser(prog="loome")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_ in (("install", "install or upgrade loome (default: user level)"),
                        ("uninstall", "remove an install and its host pointers")):
        p = sub.add_parser(name, help=help_)
        _scope_args(p)
        if name == "install":
            p.add_argument("--hooks-only", action="store_true",
                           help="with --user, upgrade existing managed code and ledger, updating only "
                                "hooks and trust in host settings. Incompatible with --skip-conflicts")
            p.epilog = "Exit 0 on success, 1 on conflict, 2 for invalid input, 3 for a partial --skip-conflicts install."
        p.add_argument("--skip-conflicts", action="store_true",
                       help="apply what is safe and leave conflicting items in place")
        p.add_argument("--dry-run", action="store_true", help="show the plan only")
    for name, help_ in (("doctor", "check the install in use (or the one named)"),
                        ("state-root", "print the state root of the install in use"),
                        ("status", "summarise the install in use and the commands to run (read-only)")):
        p = sub.add_parser(name, help=help_)
        _scope_args(p)
        if name == "doctor":
            p.add_argument("--quiet", action="store_true", help="print only problems")
            p.add_argument("--all", action="store_true",
                           help=f"list every problem (default for a long result: {DOCTOR_PER_KIND} of each kind)")
    p = sub.add_parser("restore", help="rebuild this HOME's environment from its layers")
    p.add_argument("--env", required=True, help="environment profile (core/environments/)")
    p.add_argument("--person", type=Path, help="person layer dir (the private env repo checkout)")
    p.add_argument("--central", type=Path,
                   help="the central repo checkout (every project's shared records); recorded and "
                        "kept by later restores")
    p.add_argument("--repo", type=Path, action="append", default=[], help="a clone to restore")
    p.add_argument("--stub-connectors", type=Path, metavar="DIR",
                   help="replace every connector by the recording stub; DIR/<name>.json are fixtures")
    p.add_argument("--skip-conflicts", action="store_true",
                   help="apply what is safe and leave the user's conflicting host entries in place")
    p = sub.add_parser("fingerprint", help="what this environment runs, as JSON")
    p.add_argument("--repo", type=Path, action="append", default=[], help="a clone to include")
    p = sub.add_parser("retention", help="retention pointers of a clone")
    p.add_argument("action", choices=("apply", "check"))
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--staged", action="store_true",
                   help="check: only what would stop a commit (the hook line's mode)")
    ext_cli.add_parser(sub)
    plugins_cli.add_parser(sub)
    p = sub.add_parser("migrate", help="turn existing host config into .loome/config/ (config), "
                                       "into the env repo (user), or upgrade an install's on-disk "
                                       "layout after backup and approval (layout)",
                       description="Exit codes: 0 done, up-to-date, or --dry-run; "
                                   "1 conflict or approval required (nothing changed); "
                                   "2 bad input or error; 3 secret backstop (config/user).")
    p.add_argument("what", choices=("config", "user", "layout"))
    _scope_args(p)
    p.add_argument("--from", dest="src", type=Path, help="config: repo whose host config is read")
    p.add_argument("--to", dest="dst", type=Path,
                   help="config: repo that gets .loome/config/ (default: --from); "
                        "user: the env repo checkout that gets the person layer files")
    p.add_argument("--approve", action="store_true",
                   help="layout: confirm backing up and applying the planned layout migration")
    p.add_argument("--backup-dir", type=Path, metavar="DIR",
                   help="layout: where to write the pre-migration backup "
                        "(default: <state-root>/backups/layout-<UTC>-<pid>)")
    p.add_argument("--dry-run", action="store_true", help="report only; write nothing")
    p.add_argument("--json", action="store_true", help="print the report as JSON")
    _merge_args(p)
    p = sub.add_parser("init", help="set up or recover a loome environment in one command (install, "
                                    "person layer, project repo, records, business repos, restore, "
                                    "secrets by name, doctor); rerun-safe")
    p.add_argument("--to", dest="dst", type=Path,
                   help="the project repo (kept if it is one, else cloned with --clone or created); "
                        "without it a terminal asks (a path or a git URL)")
    p.add_argument("--from", dest="src", type=Path, help="an existing workspace repo to bring over")
    p.add_argument("--clone", metavar="URL", help="clone the project repo from URL when --to is missing")
    p.add_argument("--person", metavar="DIR|URL",
                   help="the env repo: a checkout, a new directory to create, or a git URL to clone "
                        "into ~/code/<name> (default: the last restore's, else a terminal asks, else "
                        "a new local ~/code/loome-env filled from this machine's settings)")
    p.add_argument("--central", type=Path, metavar="DIR",
                   help="the central repo checkout (every project's shared records); recorded by "
                        "restore (default: the last restore's, else none)")
    p.add_argument("--env", default=None, help="the environment to restore (core/environments/: "
                                               "local, cloud, bot, colleague; default local)")
    p.add_argument("--yes", action="store_true",
                   help="no questions: conflicts with an existing repo's config are merged "
                        "(--strategy merge), REVIEW items take their recommended defaults, and "
                        "repos found by --scan are registered")
    _merge_args(p)
    p.add_argument("--answers", type=Path, metavar="FILE",
                   help="JSON file holding init choices (owner, drop, keep, person_skill, rules, "
                        "clone_repos, scan, register_repos, strategy, reconcile_trigger, "
                        "test_trigger); CLI flags override it")
    p.add_argument("--scan", action="append", default=[], metavar="DIR",
                   help="scan DIR for git repos to detect, register, sync and prepare (repeatable)")
    p.add_argument("--register-repo", action="append", default=[], metavar="NAME|PATH",
                   help="with --scan, register these discovered repos without prompting (repeatable)")
    p.add_argument("--person-skill", action="append", default=[], metavar="PATH",
                   help="a skill directory of the workspace that goes to the env repo (the person "
                        "layer) instead of the project repo (repeatable)")
    p.add_argument("--rules", type=Path, metavar="FILE",
                   help="the project rules to commit as .loome/config/rules.md (e.g. a condensed "
                        "version of the workspace's AGENTS.md); migrate config then leaves them alone")
    p.add_argument("--skip-conflicts", action="store_true",
                   help="install and restore apply what is safe and leave the user's conflicting "
                        "host entries in place (each is listed as a NOTE)")
    p.add_argument("--clone-repos", action="store_true",
                   help="clone business repos the registry names that are missing (default: list "
                        "their clone commands)")
    p.add_argument("--project", help="project slug for records (default: the workspace's "
                                     "project_id, else the repo directory name)")
    p.add_argument("--owner", metavar="USERNAME",
                   help="workflow owner username for delivery.roles.owner and intake-rules.json "
                        "(default: existing config, git user.name, or current user)")
    p.add_argument("--drop", action="append", default=[], metavar="PATH",
                   help="also leave out this path of the workspace (repeatable)")
    p.add_argument("--keep", action="append", default=[], metavar="PATH",
                   help="copy this path even where a drop rule covers it (repeatable)")
    p.add_argument("--reconcile-trigger", choices=init.RECONCILE_TRIGGERS, default=None,
                   help="feedback reconcile trigger when pipeline stages are active "
                        "(default: agent-cron; print-only, never installs OS schedules)")
    p.add_argument("--test-trigger", choices=init.TEST_TRIGGERS, default=None,
                   help="scheduled full-suite test trigger when a repo uses full_suite=scheduled "
                        "(default: agent-cron; print-only, never installs OS schedules)")
    p.add_argument("--dry-run", action="store_true", help="show the plan; write nothing")
    p = sub.add_parser("repos", help="map a project's registered business repos so sessions there "
                                     "get the project's rules and config (user install)")
    p.add_argument("action", choices=("sync", "list"))
    p.add_argument("--project", type=Path, help="sync: the project repo (default: the repo at the "
                                                "current directory if it is one, else every mapped project)")
    p.add_argument("--remove", action="store_true", help="sync: drop the project's entries")
    p = sub.add_parser("sync", help="capture this machine's host settings and records into the "
                                    "config repos (env repo, project repos), then commit, pull and "
                                    "push them; the git hooks run it on commit and push")
    p.add_argument("--repo", type=Path, help="only this project repo (default: every one restored here)")
    p.add_argument("--hook", choices=sync.HOOKS, help=argparse.SUPPRESS)
    p.add_argument("--central-from", type=Path, metavar="PROJECT_REPO",
                   help="make a worktree of PROJECT_REPO's remote default branch (under the user "
                        "state) the central place for records, record it, then sync")
    p.add_argument("--force-central", action="store_true",
                   help="with --central-from: switch this install's central place to another project")
    p.add_argument("--move-config", action="store_true",
                   help="move the project's .loome/config/ to .loome/projects/<slug>/config/ in the "
                        "central worktree and commit it (then sync pushes it)")
    p.add_argument("--settle-branch", action="store_true",
                   help="merge this checkout's record files into the store and the central branch, "
                        "then restore them from it (no commit); --repo names the checkout")
    # init's own run: a conflict init has already reported stays open (kept as the repo's).
    p.add_argument("--keep-conflicts", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--no-push", action="store_true", help="commit locally; pull and push nothing")
    p.add_argument("--records-only", action="store_true",
                   help="sync only records.loome.jsonl in the env repo (safe for bot and dirty config trees)")
    p.add_argument("--pull-only", action="store_true",
                   help="with --records-only: pull and merge remote records without committing or pushing")
    p.add_argument("--restore-person", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--debounce", type=float, default=None, help=argparse.SUPPRESS)
    p.add_argument("--yes", action="store_true", help="no questions: conflicts are merged (--strategy merge)")
    _merge_args(p)
    p = sub.add_parser("config", help="commit changed shared config files (under .loome/config/ of a project "
                                      "repo) onto its target branch without a checkout: rebase and push; "
                                      "exit 0 done or unchanged, 1 push failed, 2 invalid, 3 conflict (needs the user)")
    p.add_argument("action", choices=("commit",))
    p.add_argument("paths", nargs="+", metavar="PATH", help="files under .loome/config/ of the repo "
                   "(committed to .loome/projects/<slug>/config/ when the project's config is central)")
    p.add_argument("--repo", type=Path, required=True, help="the project repo")
    p.add_argument("--message", "-m", required=True, help="commit message")
    p.add_argument("--branch", help="target branch (default: the remote's default branch)")
    p.add_argument("--no-push", action="store_true", help="build the commit, push nothing")
    p.add_argument("--dry-run", action="store_true",
                   help="say what would be committed or what conflicts; write and fetch nothing")
    p = sub.add_parser("secret", help="set a secret's value without showing it, or check which "
                                      "secrets the connectors need are there (names only)")
    p.add_argument("action", choices=("set", "check"))
    p.add_argument("name", nargs="?", help="set: the secret's name")
    p.add_argument("words", nargs="*", metavar="-- COMMAND",
                   help="set: take the value from this command's output (a password manager, "
                        "e.g. -- op read op://Private/NAME/credential); check: the names to check")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--from-env", metavar="VAR", help="set: take the value from this environment variable")
    src.add_argument("--stdin", action="store_true", help="set: read the value from stdin")
    p = sub.add_parser("stub-mcp", help="a recording stub MCP server (stdio)")
    p.add_argument("--name", required=True)
    p.add_argument("--log", required=True)
    p.add_argument("--fixture")

    args = parser.parse_args(argv)
    out = sys.stdout
    try:
        if args.command in ("install", "uninstall"):
            hooks_only = args.command == "install" and args.hooks_only
            if hooks_only and not args.user:
                raise LoomeError("--hooks-only requires an explicit install --user --hooks-only")
            scope = _pick_scope(args, default_active=False)
            if args.command == "uninstall" and scope.kind == "user" and not args.dry_run:
                installer.check_source(SOURCE_ROOT, scope)
                if restore.teardown(SOURCE_ROOT, scope, out):
                    print("loome: some restored clones still hold loome entries; "
                          "uninstall stopped", file=sys.stderr)
                    return installer.EXIT_BLOCKED
            return installer.run(SOURCE_ROOT, scope, skip_conflicts=args.skip_conflicts,
                                 dry_run=args.dry_run, uninstall=args.command == "uninstall",
                                 out=out, hooks_only=hooks_only)
        if args.command == "restore":
            installer.check_source(SOURCE_ROOT, user_scope())
            return restore.run(SOURCE_ROOT, args.env, args.person, args.repo,
                               args.stub_connectors, out, skip_conflicts=args.skip_conflicts,
                               central=args.central)
        if args.command == "init":
            installer.check_source(SOURCE_ROOT, user_scope())
            from loome_install import migrate as _m  # noqa: PLC0415
            return init.run(SOURCE_ROOT, args.dst, args.src, args.project, args.drop, args.keep,
                            args.dry_run, out, person=args.person, clone=args.clone,
                            clone_repos=args.clone_repos, person_skill=args.person_skill,
                            central=args.central,
                            rules=args.rules, env_name=args.env,
                            skip_conflicts=args.skip_conflicts,
                            merge=_m.Merge(args.strategy, args.replace),
                            answers_file=args.answers, scan=args.scan,
                            register_repos=args.register_repo, yes=args.yes,
                            reconcile_trigger=args.reconcile_trigger,
                            test_trigger=args.test_trigger, owner=args.owner)
        if args.command == "repos":
            root = user_scope().root
            if not user_scope().ledger.is_file():
                raise LoomeError("no user install; run `install --user` (or `init`) first")
            if args.action == "list":
                print(json.dumps({"projects": repos.load(root)}, indent=2, ensure_ascii=False), file=out)
                return 0
            project = args.project
            if args.remove and project is None:
                raise LoomeError("repos sync --remove needs --project REPO")
            if project is None:
                try:
                    here = repo_root(Path.cwd())
                    project = here if repos.has_config(here, root) else None
                except LoomeError:
                    project = None
            return repos.sync(root, project, args.remove, out)
        if args.command == "fingerprint":
            return fingerprint.run(args.repo, out)
        if args.command == "ext":
            return ext_cli.run(SOURCE_ROOT, args, out)
        if args.command == "plugins":
            scope = _pick_scope(args, default_active=True)
            return plugins_cli.run(scope, SOURCE_ROOT, args, out)
        if args.command == "migrate":
            if args.what == "layout":
                if args.src or args.dst or args.strategy or args.replace:
                    raise LoomeError("migrate layout takes [--user | --repo ROOT] [--dry-run] "
                                     "[--approve] [--backup-dir DIR] [--json]")
                scope = _pick_scope(args, default_active=True)
                return layout_migrate.run(scope, dry_run=args.dry_run, approve=args.approve,
                                          backup_dir=args.backup_dir, as_json=args.json, out=out)
            if args.user or args.repo or args.approve or args.backup_dir:
                raise LoomeError(f"migrate {args.what} does not take --user, --repo, --approve or --backup-dir")
            if args.what == "user":
                if args.src or not args.dst:
                    raise LoomeError("migrate user takes --to DIR (the env repo checkout) and no --from")
                return migrate.run_user(SOURCE_ROOT, args.dst.resolve(), args.dry_run, args.json, out,
                                        _merge(args, out))
            if not args.src:
                raise LoomeError("migrate config needs --from REPO")
            src = repo_root(args.src)
            dst = repo_root(args.dst) if args.dst else src
            return migrate.run(SOURCE_ROOT, src, dst, args.dry_run, args.json, out, _merge(args, out))
        if args.command == "config":
            return config_commit.run(args.repo, args.paths, args.message, args.branch,
                                     args.no_push, out, dry_run=args.dry_run)
        if args.command == "stub-mcp":
            return stub_mcp.serve(args.name, args.fixture, args.log)
        if args.command == "secret":
            return _secret(args, out)
        if args.command == "sync":
            import math  # noqa: PLC0415
            if args.pull_only and not args.records_only:
                raise LoomeError("--pull-only requires --records-only")
            if args.restore_person and args.debounce is None:
                raise LoomeError("--restore-person requires --debounce")
            if args.debounce is not None and not args.records_only:
                raise LoomeError("--debounce requires --records-only")
            if args.pull_only and args.debounce is not None:
                raise LoomeError("--pull-only cannot be combined with --debounce")
            if args.debounce is not None and (not math.isfinite(args.debounce) or args.debounce < 0):
                raise LoomeError("--debounce must be a finite non-negative number")
            if args.central_from is not None:
                sync.setup_central(user_scope(), args.central_from, out, force=args.force_central)
            if args.move_config:
                if args.hook or args.records_only:
                    raise LoomeError("--move-config cannot be combined with --hook or --records-only")
                sync.move_config(user_scope(), out)
            if args.settle_branch:
                if args.hook or args.records_only:
                    raise LoomeError("--settle-branch cannot be combined with --hook or --records-only")
                return sync.settle_branch(user_scope().root, user_scope(), args.repo, args.no_push,
                                          _merge(args, out), out)
            if args.records_only:
                if args.debounce is not None:
                    res = sync.debounced_records_sync(
                        user_scope(), args.debounce, no_push=args.no_push, restore_person=args.restore_person, out=out
                    )
                else:
                    res = sync.records_sync(
                        user_scope(), pull_only=args.pull_only, no_push=args.no_push, out=out
                    )
                return res["exit_code"]
            if args.yes and not args.strategy:
                args.strategy = "merge"
            provisional = bool((args.hook or args.keep_conflicts) and not args.strategy
                               and not args.replace)
            if provisional:
                args.strategy = "theirs"  # a hook never asks and never overwrites the repo's value
            merge = _merge(args, out)
            merge.provisional = provisional
            return sync.run(user_scope().root, user_scope(), args.repo, args.hook, args.no_push,
                            merge, out)
        if args.command == "retention":
            root = repo_root(args.repo)
            try:
                override = restore.retention_override(SOURCE_ROOT, user_scope())
            except LoomeError as exc:
                if args.action == "check" and args.staged:
                    # The hook line: a check that cannot run allows the commit (doctor reports it).
                    print(f"NOTE    retention check not run: {exc}", file=sys.stderr)
                    return 0
                raise
            modes = retention.project_modes(root, override)
            host_files = restore.clone_host_files(SOURCE_ROOT, user_scope(), root)
            if args.action == "apply":
                res = retention.apply(root, modes, retention.filter_command(SOURCE_ROOT),
                                      retention.doctor_command(SOURCE_ROOT), host_files=host_files)
                for note in res["notes"]:
                    print(f"NOTE    {root}: {note}", file=out)
                print(f"retention applied: strip {len(res['strip'])}, ignore {len(res['ignore'])}",
                      file=out)
                return 0
            problems = retention.check(root, modes, host_files=host_files)
            if args.staged:
                problems = retention.blocking(problems)
            for prob in problems:
                print(f"PROBLEM {prob}", file=out)
            return 1 if problems else 0
        scope = _pick_scope(args, default_active=True)
        if args.command == "status":
            return _status(scope, out)
        if args.command == "state-root":
            root, origin = resolve_state_root(scope)
            print(f"{root}\t({origin}; {scope.kind} install)", file=out)
            return 0
        trig_info: list[str] = []
        problems, warnings = doctor.diagnose(scope, trusted_root=SOURCE_ROOT, trigger_info_out=trig_info)
        problems += _retention_problems()
        err = sys.stderr if args.quiet else out
        if not args.quiet:
            print(f"loome doctor: {scope.label()}", file=out)
            for info in doctor.chain_info(scope, trusted_root=SOURCE_ROOT):
                print(f"INFO    {info}", file=out)
            for info in trig_info:
                print(f"INFO    {info}", file=out)
            for w in warnings:
                print(f"WARN    {w}", file=out)
        # --quiet is what hooks and scripts read, so it stays complete.
        shown = problems if args.quiet or args.all else _shorten(problems)
        for prob in shown:
            print(f"PROBLEM {prob}", file=err)
        if len(shown) < len(problems):
            print(f"... {len(problems) - len(shown)} more not shown (doctor --all lists them)", file=err)
        if problems:
            kinds = f": {status.kinds_line(problems)}" if len(shown) < len(problems) else ""
            print(f"loome doctor: {len(problems)} problem(s){kinds}", file=err)
            if not args.quiet:
                print(f"to repair (writes): {status.repair_command(scope)}", file=out)
            return doctor.EXIT_PROBLEMS
        if not args.quiet:
            print("loome doctor: ok", file=out)
        return doctor.EXIT_OK
    except LoomeError as exc:
        print(f"loome: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
