"""status: what an agent needs to know about the install in use, in one read-only command.

    loome.py status [--user | --repo ROOT]

Agents used to explore the install and the clone with shell listings (`ls ~/.loome`,
`cat local/environment.json`, `git config core.hooksPath`, `find` for the source
checkout), and every such compound line asked for permission. This prints the same
facts and the exact commands to copy, so one allowed command answers it. It reads only.
"""

from __future__ import annotations

import json
import os
import shlex
from collections import Counter
from pathlib import Path

from . import extensions, ledger, projectcfg
from .common import (
    CATCH_UP,
    CONFIG_NAME,
    LOCAL_NAME,
    LOOME_DIRNAME,
    SOURCE_RECORD,
    LoomeError,
    Scope,
    git,
    read_deferred,
    resolve_state_root,
)

CLONES = "restored-clones.json"


# Only these names are listed, so a hooksPath pointing elsewhere cannot list another directory.
GIT_HOOKS = ("commit-msg", "post-checkout", "post-commit", "post-merge", "pre-commit",
             "pre-merge-commit", "pre-push", "pre-rebase", "prepare-commit-msg")


def restored_clones(scope: Scope) -> list[str]:
    try:
        return list(json.loads((scope.root / LOCAL_NAME / CLONES).read_text(encoding="utf-8"))["clones"])
    except (OSError, ValueError, KeyError, TypeError):
        return []


def source_checkout(scope: Scope) -> Path | None:
    """The checkout this install was last run from, when this machine recorded it.

    status prints commands that run it, so a record a repo could have brought along
    (a relative path, or one inside the repo of a repo install) is ignored.
    """
    try:
        text = (scope.root / LOCAL_NAME / SOURCE_RECORD).read_text(encoding="utf-8")
        path = Path(json.loads(text)["path"])
        if not path.is_absolute():
            return None
        if scope.kind == "repo" and path.resolve().is_relative_to(scope.host.resolve()):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return path


def _usable(source: Path | None) -> bool:
    return source is not None and (source / "install" / "loome.py").is_file()


def _source_launcher(source: Path | None) -> str:
    if _usable(source):
        return f"python3 {shlex.quote(str(source / 'install' / 'loome.py'))}"
    return "python3 <loome source checkout>/install/loome.py"


def source_line(source: Path | None) -> str:
    if source is None:
        return "source checkout: not recorded on this machine"
    if not _usable(source):
        return f"source checkout: {source} (no longer there)"
    note = "" if (source / ".git").exists() else " (not a git checkout)"
    return f"source checkout: {source}{note}"


def repair_command(scope: Scope) -> str:
    """The command that re-applies this install (files and host pointers)."""
    target = "--user" if scope.kind == "user" else f"--repo {shlex.quote(str(scope.host))}"
    return f"{_source_launcher(source_checkout(scope))} install {target}"


def kind_of(problem: str) -> str:
    """A problem's kind: the text before its first colon."""
    return problem.split(":", 1)[0]


def kinds_line(problems: list[str]) -> str:
    """Problem counts by kind, most frequent first."""
    counts = Counter(kind_of(p) for p in problems)
    return ", ".join(f"{n} {kind}" for kind, n in counts.most_common())


def _repo_lines(root: Path, scope: Scope, clones: list[str], retention: list[str] | None,
                retention_note: str | None) -> list[str]:
    """The clone around the cwd: what an agent setting it up would otherwise list by hand."""
    lines = [f"this repository: {root}"]
    if scope.kind == "user":
        lines.append(f"  restored: {'yes' if str(root) in clones else 'no'}")
    try:
        found = projectcfg.project_config(root, scope.root if scope.kind == "user" else None, mapped=False)
        config = found.config_dir if found else root / LOOME_DIRNAME / CONFIG_NAME
        names = sorted(p.name for p in config.iterdir()) if config.is_dir() else []
        where = f"{config.relative_to(found.config_dir.parents[3])}/ in the central place" if found and found.central \
            else f"{LOOME_DIRNAME}/{CONFIG_NAME}/"
        lines.append(f"  project config ({where}): " + (", ".join(names) or "none"))
        # config and rev-parse do not read the index, so they run nothing the repo configures.
        hooks_path = git(root, "config", "--get", "core.hooksPath", check=False).stdout.strip()
        found = git(root, "rev-parse", "--git-path", "hooks", check=False).stdout.strip()
        hooks_dir = root / os.path.expanduser(found) if found else None
        hooks = [n for n in GIT_HOOKS if (hooks_dir / n).is_file()] if hooks_dir else []
        lines.append(f"  git hooks: {', '.join(hooks) or 'none'} (core.hooksPath: {hooks_path or 'unset'})")
    except (OSError, ValueError) as exc:  # e.g. a setting that is not UTF-8
        lines.append(f"  not readable: {exc}")
    if retention_note:
        lines.append(f"  retention: {retention_note}")
    elif retention is None:
        lines.append("  retention: not managed by loome")
    elif retention:
        lines.append(f"  retention: {len(retention)} problem(s); first: {retention[0]}")
    else:
        lines.append("  retention: ok")
    return lines


def run(scope: Scope, out, health: tuple[list[str] | None, str],
        repo: Path | None = None, retention: list[str] | None = None,
        retention_note: str | None = None, warnings: int = 0) -> int:
    """`health` is (doctor's problems, or None with why it could not check)."""
    ref = scope.ref
    launcher = f"python3 {ref}/install/loome.py"
    print(f"loome status: {scope.label()}", file=out)
    try:
        led = ledger.load(scope)
    except LoomeError:
        print("installed: ledger unreadable (run doctor)", file=out)
        led = False
    if led is None:
        print("installed: no (run `install` from a loome source checkout)", file=out)
    elif led:
        src = led.get("source") or {}
        commit = (src.get("commit") or "unknown")[:12]
        print(f"installed: yes, from source commit {commit}"
              + (" (with local changes)" if src.get("dirty") else ""), file=out)
    source = source_checkout(scope)
    print(source_line(source), file=out)
    problems, why = health
    if problems is None:
        print(f"health: not checked ({why})", file=out)
    elif problems:
        print(f"health: {len(problems)} problem(s): {kinds_line(problems)} (`{launcher} doctor` lists them)",
              file=out)
    else:
        print("health: ok (the same checks as doctor)", file=out)
    if warnings:
        print(f"warnings: {warnings} (`{launcher} doctor` shows them)", file=out)
    root, origin = resolve_state_root(scope)
    print(f"state root: {root} ({origin})", file=out)
    clones = restored_clones(scope) if scope.kind == "user" else []
    if scope.kind == "user":
        deferred = read_deferred(scope)
        if deferred:
            print(f"records sync: deferred by a {deferred.get('hook')} hook (could not write "
                  f"{', '.join(deferred.get('blocked') or [])}); run `{CATCH_UP}`", file=out)
        env = extensions.environment(scope.root)
        if env:
            ext = (env.get("extensions") or {}).get("person", True)
            posture = ", ".join(f"{k}={v}" for k, v in sorted((env.get("posture") or {}).items()))
            print(f"environment: {env.get('env')} (person extensions: {ext}"
                  + (f"; posture: {posture}" if posture else "") + ")", file=out)
            files = (env.get("permissions") or {}).get("files") or {}
            if files.get("allow"):
                print("project file edits: no prompt for "
                      + ", ".join(p for _v, p in files["allow"]) + "; ask for "
                      + (", ".join(p for _v, p in files.get("ask", [])) or "nothing"), file=out)
            if env.get("person_dir"):
                print(f"person layer: {env['person_dir']} -> {scope.root / 'user'}", file=out)
        else:
            print("environment: none restored yet", file=out)
        print("restored clones: " + (", ".join(clones) if clones else "none"), file=out)
    if repo is not None:
        for line in _repo_lines(repo, scope, clones, retention, retention_note):
            print(line, file=out)
    print("commands (run each alone, exactly as shown; they print their own result):", file=out)
    from_source = _source_launcher(source)
    rows = [
        ("check this install", f"{launcher} doctor"),
        ("this summary", f"{launcher} status"),
        ("all commands and options", f"{launcher} --help"),
        ("repair this install and its host pointers (writes)", repair_command(scope)),
        # restore and install refuse to run from an installed copy.
        ("rebuild an environment (writes)", f"{from_source} restore --env local|cloud|bot|colleague "
                                            "[--person DIR] [--repo CLONE]"),
        ("retention of a clone (asks permission)", f"{launcher} retention check --repo CLONE"),
        ("the project data store", f"python3 -B {ref}/core/delivery-workflow/delivery.py data q --kind KIND --brief"),
    ]
    for what, cmd in rows:
        print(f"  {what}: {cmd}", file=out)
    print(f"docs: read {ref}/install/README.md and {ref}/core/router.md with your file-reading tool",
          file=out)
    return 0
