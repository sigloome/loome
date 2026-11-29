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

from . import extensions, ledger
from .common import (
    CONFIG_NAME,
    LOCAL_NAME,
    LOOME_DIRNAME,
    SOURCE_RECORD,
    LoomeError,
    Scope,
    git,
    resolve_state_root,
)

CLONES = "restored-clones.json"


def _clones(scope: Scope) -> list[str]:
    try:
        return list(json.loads((scope.root / LOCAL_NAME / CLONES).read_text(encoding="utf-8"))["clones"])
    except (OSError, ValueError, KeyError, TypeError):
        return []


def source_checkout(scope: Scope) -> Path | None:
    """The checkout this install was last run from, when this machine recorded it."""
    try:
        text = (scope.root / LOCAL_NAME / SOURCE_RECORD).read_text(encoding="utf-8")
        return Path(json.loads(text)["path"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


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


def _repo_lines(root: Path, scope: Scope, clones: list[str], retention: list[str] | None) -> list[str]:
    """The clone around the cwd: what an agent setting it up would otherwise list by hand."""
    lines = [f"this repository: {root}"]
    if scope.kind == "user":
        lines.append(f"  restored: {'yes' if str(root) in clones else 'no'}")
    config = root / LOOME_DIRNAME / CONFIG_NAME
    names = sorted(p.name for p in config.iterdir()) if config.is_dir() else []
    lines.append(f"  project config ({LOOME_DIRNAME}/{CONFIG_NAME}/): " + (", ".join(names) or "none"))
    hooks_path = git(root, "config", "--get", "core.hooksPath", check=False).stdout.strip()
    found = git(root, "rev-parse", "--git-path", "hooks", check=False).stdout.strip()
    hooks_dir = root / os.path.expanduser(found) if found else None
    hooks = sorted(p.name for p in hooks_dir.iterdir()
                   if p.is_file() and not p.name.endswith(".sample")) if hooks_dir and hooks_dir.is_dir() else []
    lines.append(f"  git hooks: {', '.join(hooks) or 'none'} (core.hooksPath: {hooks_path or 'unset'})")
    if retention is None:
        lines.append("  retention: not managed by loome")
    elif retention:
        lines.append(f"  retention: {len(retention)} problem(s); first: {retention[0]}")
    else:
        lines.append("  retention: ok")
    return lines


def run(scope: Scope, out, health: tuple[list[str] | None, str],
        repo: Path | None = None, retention: list[str] | None = None) -> int:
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
    root, origin = resolve_state_root(scope)
    print(f"state root: {root} ({origin})", file=out)
    clones = _clones(scope) if scope.kind == "user" else []
    if scope.kind == "user":
        env = extensions.environment(scope.root)
        if env:
            ext = (env.get("extensions") or {}).get("person", True)
            posture = ", ".join(f"{k}={v}" for k, v in sorted((env.get("posture") or {}).items()))
            print(f"environment: {env.get('env')} (person extensions: {ext}"
                  + (f"; posture: {posture}" if posture else "") + ")", file=out)
            if env.get("person_dir"):
                print(f"person layer: {env['person_dir']} -> {scope.root / 'user'}", file=out)
        else:
            print("environment: none restored yet", file=out)
        print("restored clones: " + (", ".join(clones) if clones else "none"), file=out)
    if repo is not None:
        for line in _repo_lines(repo, scope, clones, retention):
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
        ("retention of a clone", f"{launcher} retention check --repo CLONE"),
        ("the project data store", f"python3 -B {ref}/core/delivery-workflow/delivery.py data q --kind KIND --brief"),
    ]
    for what, cmd in rows:
        print(f"  {what}: {cmd}", file=out)
    print(f"docs: read {ref}/install/README.md and {ref}/core/router.md with your file-reading tool",
          file=out)
    return 0
