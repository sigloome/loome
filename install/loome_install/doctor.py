"""doctor: check one install (files against the ledger, host pointers, ignore rules)."""

from __future__ import annotations

import os
from pathlib import Path

from . import ledger as ledger_mod
from . import extensions, pointers, repos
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
    git,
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
    if scope.kind == "user":
        problems.extend(repos.problems(root))
    problems.extend(machine_data_shared(scope))
    warnings.extend(machine_only_data(scope))
    return problems, warnings


# Machine-only data (docs/decisions.md 2026-11-28: data that exists only on this machine
# stays local for now; doctor flags it as not recoverable).
_MACHINE_ONLY = ("secrets.env", ".db", ".db-wal", ".db-shm", ".sqlite")
_UNTRACK = " (untrack it with `git rm --cached <path>`, then ignore it)"


def _tracked(repo: Path, prefix: str = "") -> list[str]:
    try:
        # No fsmonitor: a repo's own config must not make doctor run its command.
        proc = git(repo, "-c", "core.fsmonitor=false", "ls-files", "-z", "--", prefix or ".",
                   check=False)
    except OSError:  # no git on this machine: nothing to report
        return []
    return [f for f in proc.stdout.split("\0") if f] if proc.returncode == 0 else []


def _listed(hits: list[str]) -> str:
    return ", ".join(hits[:5]) + (" …" if len(hits) > 5 else "")


def machine_data_shared(scope: Scope) -> list[str]:
    """Machine-only files git tracks where they would be committed or synced: a repo
    install's local/, or the env repo the person layer comes from."""
    if scope.kind == "repo":
        rel = scope.root.relative_to(scope.host).as_posix()
        hits = _tracked(scope.host, f"{rel}/{LOCAL_NAME}/")
        return ([f"machine-only data is tracked by git and would be committed: {_listed(hits)}"
                 + _UNTRACK] if hits else [])
    person = extensions.environment(scope.root).get("person_dir")
    if not person or not (Path(person) / ".git").exists():
        return []
    hits = [f for f in _tracked(Path(person))
            if f.endswith(_MACHINE_ONLY) or f.split("/", 1)[0] in (LOCAL_NAME, "data")]
    return ([f"the env repo {person} tracks machine-only data, which syncing would copy to "
             f"other machines: {_listed(hits)}" + _UNTRACK] if hits else [])


def machine_only_data(scope: Scope) -> list[str]:
    """The project data store when nothing else holds a copy of it."""
    state, _origin = resolve_state_root(scope)
    override = os.environ.get("LOOME_DATA_DB")  # the store's own override (core/store)
    db = Path(override).expanduser() if override else state / "data" / "loome.db"
    if not db.is_file() or db.stat().st_size == 0 or db.suffix == ".jsonl":
        return []
    # Writes may still sit in the write-ahead log next to the database.
    changed = max(p.stat().st_mtime for p in (db, db.with_name(db.name + "-wal"))
                  if p.is_file())
    if any(e.stat().st_mtime >= changed for e in db.parent.glob("*.jsonl")):
        return []  # an export at least as new: the user decides where it is kept
    return [f"the project data store {db} exists only on this machine and cannot be recovered "
            f"if it is lost; export it with `python3 -B {scope.ref}/core/delivery-workflow/"
            f"delivery.py data export --include-private --out {db.parent}/loome.jsonl` and keep "
            "a copy where it is backed up"]
