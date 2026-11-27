"""install / uninstall: plan every change first, then apply or refuse.

File ownership is decided by hash against the ledger (no three-way merge):
  - a managed file whose disk hash equals the ledger hash is ours to rewrite;
  - any other difference is a conflict: by default nothing is written and the
    conflicts are listed; with skip_conflicts the rest is applied and the
    conflicting files are left as they are.
User-owned files (.loome/config/) are created when missing and never touched.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from . import ledger as ledger_mod
from . import pointers
from .common import (
    INSTALLED_GROUPS,
    LEDGER_PATH,
    LOCAL_DIR,
    LOOME_DIR,
    TEMPLATES_DIR,
    LoomeError,
    git,
    is_excluded,
    is_executable,
    sha256_bytes,
    sha256_file,
    write_atomic,
)

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_ERROR = 2
EXIT_PARTIAL = 3


@dataclass
class Plan:
    writes: list = field(default_factory=list)  # (rel, src Path, sha, executable, reason)
    chmods: list = field(default_factory=list)  # (rel, executable)
    deletes: list = field(default_factory=list)  # rel
    user_creates: list = field(default_factory=list)  # (rel, src Path)
    pointer_writes: list = field(default_factory=list)  # (record, detail)
    pointer_removes: list = field(default_factory=list)  # record
    conflicts: list = field(default_factory=list)  # message
    notes: list = field(default_factory=list)  # message
    ledger: dict = field(default_factory=ledger_mod.empty)

    def changes(self) -> int:
        return sum(
            len(x)
            for x in (
                self.writes,
                self.chmods,
                self.deletes,
                self.user_creates,
                self.pointer_writes,
                self.pointer_removes,
            )
        )


# --- source enumeration -----------------------------------------------------


def source_files(source: Path) -> dict[str, Path]:
    """Map target-relative paths (.loome/...) to source files."""
    out = {}
    for group in INSTALLED_GROUPS:
        base = source / group
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            rel_src = path.relative_to(source)
            if path.is_dir() or is_excluded(rel_src):
                continue
            if rel_src.parts[:2] == tuple(TEMPLATES_DIR.split("/")):
                continue  # templates are installed as user-owned files below
            out[f"{LOOME_DIR}/{rel_src.as_posix()}"] = path
    return out


def template_files(source: Path) -> dict[str, Path]:
    base = source / TEMPLATES_DIR
    out = {}
    if base.is_dir():
        for path in sorted(base.rglob("*")):
            rel = path.relative_to(base)
            if path.is_file() and not is_excluded(rel):
                out[f"{LOOME_DIR}/{rel.as_posix()}"] = path
    return out


def desired_pointers(source: Path, files: dict[str, Path]) -> list[dict]:
    skills = sorted(
        str(Path(rel).parent) for rel in files if Path(rel).name == "SKILL.md"
    )
    names = [Path(s).name for s in skills]
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        raise LoomeError(f"duplicate skill names: {', '.join(sorted(dupes))}")
    records = [pointers.local_ignore_record()]
    for rel in sorted(files):
        if Path(rel).name != "pointers.json":
            continue
        declared_by = str(Path(rel).parent.relative_to(LOOME_DIR))
        try:
            spec = json.loads(files[rel].read_text(encoding="utf-8"))
        except ValueError as exc:
            raise LoomeError(f"{declared_by}/pointers.json: {exc}") from exc
        for item in spec.get("pointers", []):
            records.extend(pointers.expand(item, declared_by, skills))
    seen = set()
    for rec in records:
        k = pointers.key(rec)
        if k in seen:
            raise LoomeError(f"pointer declared twice: {pointers.describe(rec)}")
        seen.add(k)
    return records


def source_info(source: Path) -> dict:
    proc = git(source, "rev-parse", "HEAD", check=False)
    commit = proc.stdout.strip() if proc.returncode == 0 else None
    status = git(source, "status", "--porcelain", "--", *INSTALLED_GROUPS, check=False)
    return {"commit": commit, "dirty": bool(status.stdout.strip())}


# --- planning ---------------------------------------------------------------


def plan_install(source: Path, target: Path, uninstall: bool = False) -> Plan:
    old = ledger_mod.load(target) or ledger_mod.empty()
    old_files = old["files"]
    old_ptrs = {pointers.key(r): r for r in old["pointers"]}

    if uninstall:
        files, templates, want_ptrs = {}, {}, []
    else:
        files = source_files(source)
        templates = template_files(source)
        want_ptrs = desired_pointers(source, files)

    p = Plan()
    p.ledger["source"] = old.get("source") if uninstall else source_info(source)
    new_files = p.ledger["files"]

    for rel, src in files.items():
        data = src.read_bytes()
        sha = sha256_bytes(data)
        exe = is_executable(src)
        dest = target / rel
        prev = old_files.get(rel)
        entry = {"sha256": sha, "owner": "loome"}
        if prev and prev.get("owner") == "user":
            p.conflicts.append(f"{rel}: registered as user-owned, now shipped by loome")
            new_files[rel] = prev
            continue
        if dest.is_symlink() or (dest.exists() and not dest.is_file()):
            p.conflicts.append(f"{rel}: exists and is not a regular file")
            if prev:
                new_files[rel] = prev
            continue
        if not dest.exists():
            p.writes.append((rel, src, sha, exe, "restore" if prev else "add"))
            new_files[rel] = entry
            continue
        disk = sha256_file(dest)
        if disk == sha:
            if is_executable(dest) != exe:
                p.chmods.append((rel, exe))
            new_files[rel] = entry
        elif prev and disk == prev["sha256"]:
            p.writes.append((rel, src, sha, exe, "update"))
            new_files[rel] = entry
        elif prev:
            p.conflicts.append(f"{rel}: modified locally (hash differs from ledger)")
            new_files[rel] = prev
        else:
            p.conflicts.append(f"{rel}: unmanaged file in the way")

    for rel, prev in old_files.items():
        if rel in files or rel in templates:
            continue
        if prev.get("owner") == "user":
            if uninstall:
                p.notes.append(f"{rel}: user-owned, kept")
            continue
        dest = target / rel
        if not dest.exists():
            continue
        if dest.is_file() and sha256_file(dest) == prev["sha256"]:
            p.deletes.append(rel)
        else:
            p.conflicts.append(f"{rel}: no longer shipped but modified locally")
            new_files[rel] = prev

    for rel, src in templates.items():
        if not (target / rel).exists():
            p.user_creates.append((rel, src))
        new_files[rel] = {"owner": "user"}

    want_keys = set()
    for rec in want_ptrs:
        k = pointers.key(rec)
        want_keys.add(k)
        prev = old_ptrs.get(k)
        action, detail = pointers.plan(target, rec, prev)
        if action == "conflict":
            p.conflicts.append(detail)
            if prev:
                p.ledger["pointers"].append(prev)
        elif action == "write":
            p.pointer_writes.append((dict(rec, written=True), detail))
            p.ledger["pointers"].append(dict(rec, written=True))
        else:
            written = bool(prev and prev.get("written"))
            p.ledger["pointers"].append(dict(rec, written=written))

    for k, prev in old_ptrs.items():
        if k in want_keys:
            continue
        if uninstall and prev["kind"] == "gitignore-line" and (target / LOCAL_DIR).exists():
            p.notes.append(".gitignore entry for .loome/local/ kept: the directory still exists")
            continue
        p.pointer_removes.append(prev)

    return p


# --- applying ---------------------------------------------------------------


def apply_plan(target: Path, p: Plan, uninstall: bool = False) -> list[str]:
    notes = list(p.notes)
    for rel, src, _sha, exe, _reason in p.writes:
        write_atomic(target / rel, src.read_bytes(), executable=exe)
    for rel, exe in p.chmods:
        os.chmod(target / rel, 0o755 if exe else 0o644)
    for rel, src in p.user_creates:
        write_atomic(target / rel, src.read_bytes())
    for rel in p.deletes:
        (target / rel).unlink()
        _rmdir_empty((target / rel).parent, target / LOOME_DIR)
    for rec, _detail in p.pointer_writes:
        pointers.apply(target, rec)
    for rec in p.pointer_removes:
        note = pointers.remove(target, rec)
        if note:
            notes.append(note)

    if uninstall:
        leftovers = [r for r, e in p.ledger["files"].items() if e.get("owner") == "loome"]
        if not leftovers and not p.ledger["pointers"]:
            ledger_path = target / LEDGER_PATH
            if ledger_path.exists():
                ledger_path.unlink()
            _rmdir_empty(target / LOOME_DIR, target)
            return notes
    else:
        (target / LOCAL_DIR).mkdir(parents=True, exist_ok=True)
    ledger_mod.save(target, p.ledger)
    return notes


def _rmdir_empty(path: Path, stop: Path) -> None:
    """Remove empty directories from path upwards, staying strictly inside stop."""
    while path != stop and stop in path.parents and path.is_dir() and not any(path.iterdir()):
        path.rmdir()
        path = path.parent


# --- entry points -----------------------------------------------------------


def check_source(source: Path, target: Path) -> None:
    if (source / Path(LEDGER_PATH).name).exists() or source.name == LOOME_DIR:
        raise LoomeError("install must run from a loome source checkout, not an installed copy")
    if not (source / "install" / "loome.py").is_file():
        raise LoomeError(f"{source} does not look like a loome source checkout")
    if target.resolve() == source.resolve() / LOOME_DIR:
        raise LoomeError("target must be a repository root, not its .loome/")


def report(p: Plan, out) -> None:
    for rel, _src, _sha, _exe, reason in p.writes:
        print(f"  {reason:8} {rel}", file=out)
    for rel, exe in p.chmods:
        print(f"  chmod    {rel} ({'+x' if exe else '-x'})", file=out)
    for rel in p.deletes:
        print(f"  delete   {rel}", file=out)
    for rel, _src in p.user_creates:
        print(f"  create   {rel} (user-owned)", file=out)
    for _rec, detail in p.pointer_writes:
        print(f"  pointer  {detail}", file=out)
    for rec in p.pointer_removes:
        if rec.get("written"):
            print(f"  unpoint  {pointers.describe(rec)}", file=out)


def run(source: Path, target: Path, *, skip_conflicts: bool, dry_run: bool,
        uninstall: bool, out) -> int:
    check_source(source, target)
    if uninstall and ledger_mod.load(target) is None:
        print("nothing to uninstall: no install ledger", file=out)
        return EXIT_OK
    p = plan_install(source, target, uninstall=uninstall)
    verb = "uninstall" if uninstall else "install"
    if p.conflicts:
        print(f"{verb}: {len(p.conflicts)} conflict(s):", file=out)
        for c in p.conflicts:
            print(f"  CONFLICT {c}", file=out)
        if not skip_conflicts:
            print(f"{verb} blocked; nothing was changed. Resolve the conflicts, or rerun "
                  "with --skip-conflicts to leave them in place.", file=out)
            return EXIT_BLOCKED
    if dry_run:
        print(f"{verb} (dry run): {p.changes()} change(s)", file=out)
        report(p, out)
        return EXIT_PARTIAL if p.conflicts else EXIT_OK
    notes = apply_plan(target, p, uninstall=uninstall)
    print(f"{verb}: {p.changes()} change(s)", file=out)
    report(p, out)
    for n in notes:
        print(f"  note     {n}", file=out)
    if p.conflicts:
        print(f"{verb} applied; {len(p.conflicts)} conflict(s) left in place (listed above).",
              file=out)
        return EXIT_PARTIAL
    return EXIT_OK
