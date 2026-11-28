"""doctor: check one install (files against the ledger, host pointers, ignore rules)."""

from __future__ import annotations

from pathlib import Path

from . import ledger as ledger_mod
from . import extensions, pointers
from .common import (
    CONFIG_NAME,
    LEDGER_NAME,
    LOCAL_NAME,
    USER_NAME,
    LoomeError,
    Scope,
    is_excluded,
    is_ignored,
    resolve_state_root,
    sha256_file,
    user_scope,
)

EXIT_OK = 0
EXIT_PROBLEMS = 1
EXIT_ERROR = 2


def diagnose(scope: Scope) -> tuple[list[str], list[str]]:
    """Return (problems, warnings). Raises LoomeError when it cannot check."""
    led = ledger_mod.load(scope)
    if led is None:
        raise LoomeError(f"no install ledger at {scope.ledger}; run loome install first")
    problems: list[str] = []
    warnings: list[str] = []
    root = scope.root

    for rel, entry in sorted(led["files"].items()):
        path = root / rel
        if entry.get("owner") == "user":
            if not path.exists():
                warnings.append(f"user-owned file missing: {rel} (install recreates it)")
            continue
        if not path.is_file() or path.is_symlink():
            problems.append(f"missing: {rel}")
        elif sha256_file(path) != entry["sha256"]:
            problems.append(f"modified: {rel}")

    skip = {root / LOCAL_NAME, root / CONFIG_NAME, root / USER_NAME}
    for path in sorted(root.rglob("*")):
        if any(d == path or d in path.parents for d in skip):
            continue
        rel = path.relative_to(root).as_posix()
        # secrets.env is the machine layer's default secret store (secrets.py), kept on uninstall.
        # permission-rules.json and posture-values.json record loome's own host permission
        # rules and posture values (pointers.py).
        if path.is_dir() or rel in (LEDGER_NAME, "secrets.env", "permission-rules.json",
                                    "posture-values.json") \
                or is_excluded(Path(rel)):
            continue
        if rel not in led["files"]:
            problems.append(f"unmanaged: {rel}")

    # Pointers are recomputed from the installed copy, then compared with disk.
    found = pointers.discover(scope, [root])
    want = pointers.desired(root, scope, found)
    found_keys = {pointers.key(r) for r in found}
    want_keys = {pointers.key(r) for r in want}
    for rec in want:
        if pointers.key(rec) not in found_keys:
            why = pointers.blocker(scope, rec, set())
            problems.append(f"pointer missing: {pointers.describe(rec)}"
                            + (f" ({why})" if why else ""))
    for rec in found:
        if pointers.key(rec) not in want_keys:
            problems.append(f"pointer stale: {pointers.describe(rec)}")
        else:
            issue = pointers.problem(scope, rec)
            if issue:
                problems.append(f"pointer broken: {issue}")

    # Host-specific advice (e.g. hooks a host will not run until trusted).
    pattern = pointers.command_pattern(scope, root)
    for _pkg, mod in pointers.adapter_modules(root, scope):
        if hasattr(mod, "doctor_warnings"):
            warnings.extend(mod.doctor_warnings(
                pointers.adapter_context(scope),
                lambda item: any(pattern.search(c) for c in pointers.commands_in(item))))

    # The user's own extensions: clashes, missing content or externals, project denies.
    ids = [sp.get("id") for sp in pointers.load_specs(root, scope) if sp.get("kind") == "hook"]
    ext_problems, ext_warnings = extensions.check(
        scope, pointers.skills_in(root), ids, extensions.git_toplevel(Path.cwd()))
    problems.extend(ext_problems)
    warnings.extend(ext_warnings)

    if scope.kind == "repo":
        if not is_ignored(scope.host, pointers.LOCAL_PROBE):
            problems.append(".loome/local/ is not git-ignored")
        state, origin = resolve_state_root(scope)
        try:
            rel_state = state.resolve().relative_to(scope.host).as_posix()
        except ValueError:
            rel_state = None
        if rel_state is not None and not is_ignored(scope.host, f"{rel_state}/.probe"):
            problems.append(f"state root {rel_state}/ ({origin}) is inside the repo "
                            "but not git-ignored")
        if user_scope().ledger.is_file():
            warnings.append("a user-level install also exists; inside this repo the repo "
                            "install is in use (records go to its local/)")
    return problems, warnings
