"""doctor: compare the install ledger with the disk and the host pointers."""

from __future__ import annotations

from pathlib import Path

from . import ledger as ledger_mod
from . import pointers
from .common import (
    CONFIG_DIR,
    LEDGER_PATH,
    LOCAL_DIR,
    LOOME_DIR,
    LoomeError,
    is_excluded,
    is_ignored,
    resolve_state_root,
    sha256_file,
)

EXIT_OK = 0
EXIT_PROBLEMS = 1
EXIT_ERROR = 2


def diagnose(repo: Path) -> tuple[list[str], list[str]]:
    """Return (problems, warnings). Raises LoomeError when it cannot check."""
    led = ledger_mod.load(repo)
    if led is None:
        raise LoomeError(f"no install ledger at {LEDGER_PATH}; run loome install first")
    problems: list[str] = []
    warnings: list[str] = []

    for rel, entry in sorted(led["files"].items()):
        path = repo / rel
        if entry.get("owner") == "user":
            if not path.exists():
                warnings.append(f"user-owned file missing: {rel} (install recreates it)")
            continue
        if not path.is_file() or path.is_symlink():
            problems.append(f"missing: {rel}")
        elif sha256_file(path) != entry["sha256"]:
            problems.append(f"modified: {rel}")

    skip_dirs = {repo / LOCAL_DIR, repo / CONFIG_DIR}
    loome = repo / LOOME_DIR
    if loome.is_dir():
        for path in sorted(loome.rglob("*")):
            if any(d == path or d in path.parents for d in skip_dirs):
                continue
            rel = path.relative_to(repo).as_posix()
            if path.is_dir() or rel == LEDGER_PATH or is_excluded(Path(rel)):
                continue
            if rel not in led["files"]:
                problems.append(f"unmanaged: {rel}")

    has_ignore_record = False
    for rec in led["pointers"]:
        has_ignore_record |= rec["kind"] == "gitignore-line"
        issue = pointers.check(repo, rec)
        if issue:
            problems.append(f"pointer: {issue}")
    if not has_ignore_record and not is_ignored(repo, pointers.LOCAL_PROBE):
        problems.append("pointer: .loome/local/ is not git-ignored")

    root, origin = resolve_state_root(repo)
    try:
        rel_root = root.resolve().relative_to(repo.resolve()).as_posix()
    except ValueError:
        rel_root = None
    if rel_root is not None and not is_ignored(repo, f"{rel_root}/.probe"):
        problems.append(f"state root {rel_root}/ ({origin}) is inside the repo but not git-ignored")
    return problems, warnings
