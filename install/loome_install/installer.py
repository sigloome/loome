"""install / uninstall: plan every change first, then apply or refuse.

Files copied into the install root are owned by hash (no three-way merge):
  - a managed file whose disk hash equals the ledger hash is ours to rewrite;
  - any other difference is a conflict: by default nothing is written and the
    conflicts are listed; with skip_conflicts the rest is applied and the
    conflicting files are left as they are.
User-owned files (config/) are created when missing and never touched.

Host pointers are stateless: every run finds loome's existing pointers on
disk, deletes them and writes the desired set again, so the result depends
only on the source and the scope (see pointers.py).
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
    LEDGER_NAME,
    SOURCE_RECORD,
    TEMPLATES_DIR,
    LoomeError,
    Scope,
    dump_json,
    git,
    is_excluded,
    is_executable,
    rmdir_empty,
    sha256_bytes,
    sha256_file,
    write_atomic,
)

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_ERROR = 2
EXIT_PARTIAL = 3
SKIPPED_RECORD = "skipped-pointers.json"  # in the install's local/


@dataclass
class Plan:
    writes: list = field(default_factory=list)  # (rel, src Path, executable, reason)
    chmods: list = field(default_factory=list)  # (rel, executable)
    deletes: list = field(default_factory=list)  # rel
    user_creates: list = field(default_factory=list)  # (rel, src Path)
    ptr_remove: list = field(default_factory=list)  # every pointer found on disk
    ptr_write: list = field(default_factory=list)  # every desired pointer
    ptr_added: list = field(default_factory=list)  # net additions, for the report
    ptr_dropped: list = field(default_factory=list)  # net removals, for the report
    trigger_removals: list = field(default_factory=list)  # managed triggers removed on uninstall
    conflicts: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    skipped: list = field(default_factory=list)  # wanted pointers left out because something else is in the way
    ledger: dict = field(default_factory=ledger_mod.empty)
    hooks_only: bool = False

    def changes(self) -> int:
        return sum(len(x) for x in (self.writes, self.chmods, self.deletes,
                                    self.user_creates, self.ptr_added, self.ptr_dropped,
                                    self.trigger_removals))


# --- source enumeration -----------------------------------------------------


def source_files(source: Path) -> dict[str, Path]:
    """Map root-relative paths to source files."""
    out = {}
    tmpl = tuple(TEMPLATES_DIR.split("/"))
    for group in INSTALLED_GROUPS:
        base = source / group
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            rel = path.relative_to(source)
            if path.is_dir() or is_excluded(rel) or rel.parts[: len(tmpl)] == tmpl:
                continue
            out[rel.as_posix()] = path
    return out


def template_files(source: Path) -> dict[str, Path]:
    base = source / TEMPLATES_DIR
    out = {}
    if base.is_dir():
        for path in sorted(base.rglob("*")):
            rel = path.relative_to(base)
            if path.is_file() and not is_excluded(rel):
                out[rel.as_posix()] = path
    return out


def source_info(source: Path) -> dict:
    """The commit the installed tree comes from, and whether it has local changes.

    The commit is the last one touching an installed group, so commits that only
    change dev/, docs/ or other uninstalled paths leave the recorded source (and
    `loome fingerprint`) unchanged. HEAD is the fallback when no commit touches
    them (or when `git log` fails); outside a git checkout the commit is None.
    In a shallow clone whose history stops after that commit, the oldest fetched
    commit counts as touching every path, so the recorded commit can differ from
    a full clone's for the same tree; the installed-files hash still matches.
    `dirty` counts only changed paths install would copy (not .DS_Store and
    the like).
    """
    head = git(source, "rev-parse", "HEAD", check=False)
    if head.returncode != 0:
        return {"commit": None, "dirty": False}
    last = git(source, "log", "-1", "--format=%H", "--", *INSTALLED_GROUPS, check=False)
    commit = last.stdout.strip() if last.returncode == 0 else ""
    status = git(source, "status", "--porcelain", "-z", "--", *INSTALLED_GROUPS, check=False)
    # -z entries: "XY path", with a rename's original path as the next entry.
    paths, entries = [], iter(status.stdout.split("\0"))
    for entry in entries:
        if len(entry) > 3:
            paths.append(entry[3:])
            if entry[0] in "RC":
                next(entries, None)  # the original path of a rename or copy
    dirty = any(not is_excluded(Path(p)) for p in paths)
    return {"commit": commit or head.stdout.strip(), "dirty": dirty}


# --- planning ---------------------------------------------------------------


def plan(source: Path, scope: Scope, uninstall: bool = False, *, hooks_only: bool = False) -> Plan:
    old = ledger_mod.load(scope) or ledger_mod.empty()
    old_files = old["files"]
    if hooks_only and (scope.kind != "user" or uninstall or
                       old_files.get("install/loome.py", {}).get("owner") != "loome"):
        raise LoomeError("--hooks-only requires an existing user install. For a new install use install --user.")
    files = {} if uninstall else source_files(source)
    templates = {} if uninstall else template_files(source)

    p = Plan(hooks_only=hooks_only)
    p.ledger["source"] = old.get("source") if uninstall else source_info(source)
    if not uninstall and (not hooks_only or old.get("permission_record")):
        p.ledger["permission_record"] = True
    new_files = p.ledger["files"]
    root = scope.root

    for rel, src in files.items():
        sha = sha256_bytes(src.read_bytes())
        exe = is_executable(src)
        dest = root / rel
        prev = old_files.get(rel)
        entry = {"sha256": sha, "owner": "loome"}
        if prev and prev.get("owner") == "user":
            p.conflicts.append(f"{rel}: registered as user-owned, now shipped by loome")
            new_files[rel] = prev
        elif dest.is_symlink() or (dest.exists() and not dest.is_file()):
            p.conflicts.append(f"{rel}: exists and is not a regular file")
            if prev:
                new_files[rel] = prev
        elif not dest.exists():
            p.writes.append((rel, src, exe, "restore" if prev else "add"))
            new_files[rel] = entry
        else:
            disk = sha256_file(dest)
            if disk == sha:
                if is_executable(dest) != exe:
                    p.chmods.append((rel, exe))
                new_files[rel] = entry
            elif prev and disk == prev["sha256"]:
                p.writes.append((rel, src, exe, "update"))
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
        dest = root / rel
        if not dest.exists():
            continue
        if dest.is_file() and sha256_file(dest) == prev["sha256"]:
            p.deletes.append(rel)
        else:
            p.conflicts.append(f"{rel}: no longer shipped but modified locally")
            new_files[rel] = prev

    for rel, src in templates.items():
        if not hooks_only and not (root / rel).exists():
            p.user_creates.append((rel, src))
        new_files[rel] = {"owner": "user"}

    _plan_pointers(source, scope, p, uninstall=uninstall)
    if uninstall and scope.kind == "user":
        trees = [source] if source.resolve() == root.resolve() else [source, root]
        p.trigger_removals = pointers.discover_triggers(scope, trees)
    return p


def _plan_pointers(source: Path, scope: Scope, p: Plan, *, uninstall: bool = False) -> None:
    """Plan host pointer removals, writes, and conflicts for `scope` using `source` declarations."""
    root = scope.root
    trees = [source] if source.resolve() == root.resolve() else [source, root]
    # Pointers: find what is ours (declared by the source or the installed
    # copy), delete all of it, write the desired set.
    found = pointers.discover(scope, trees)
    want = (pointers.kept_user_trust(source, scope) if uninstall
            else pointers.desired(source, scope, found))
    if p.hooks_only:
        # Keep unrelated drift visible. Recheck the selected changes alone, since the
        # same host file can contain both a conflicting setting and a hook trust table.
        full = Plan()
        _plan_pointer_changes(source, scope, full, found, want)
        is_hook = pointers.hook_selector(scope, trees)
        _plan_pointer_changes(source, scope, p, [r for r in found if is_hook(r)],
                              [r for r in want if is_hook(r)])
        p.notes.extend(f"non-hook conflict left unchanged: {c}" for c in full.conflicts if c not in p.conflicts)
        if full.conflicts or any(not is_hook(r) for r in full.ptr_added + full.ptr_dropped):
            p.notes.append("Other host differences remain. Inspect with python3 ~/.loome/install/loome.py doctor --user --all")
        return
    if uninstall:
        keep = [r for r in found if r["kind"] == "gitignore-line" and scope.local.exists()]
        if keep:
            p.notes.append(".gitignore entry for .loome/local/ kept: the directory still exists")
        found = [r for r in found if r not in keep]
    _plan_pointer_changes(source, scope, p, found, want, uninstall=uninstall)


def _plan_pointer_changes(source: Path, scope: Scope, p: Plan, found: list, want: list, *,
                          uninstall: bool = False) -> None:
    want_keys = {pointers.key(r) for r in want}
    # An exact symlink, TOML table, AGENTS.md block, json-member or toml-key that is already
    # right stays in place: rewriting would add unlink/recreate churn or move it to the end of
    # its file. Likewise, a json-list-item group whose desired set equals what is already on
    # disk stays in place so removing and re-adding items never prunes and reorders top-level
    # keys (such as `hooks` in settings.json).
    unchanged = {pointers.key(r) for r in found
                 if r["kind"] in ("symlink", "toml-table", "agents-md", "json-member", "toml-key")
                 and pointers.key(r) in want_keys}
    list_found: dict[tuple, set] = {}
    list_want: dict[tuple, list] = {}
    for r in found:
        if r["kind"] == "json-list-item":
            list_found.setdefault((r["file"], tuple(r["path"])), set()).add(pointers.key(r))
    for r in want:
        if r["kind"] == "json-list-item":
            list_want.setdefault((r["file"], tuple(r["path"])), []).append(r)
    for slot, fkeys in list_found.items():
        wrecs = list_want.get(slot, [])
        if fkeys == {pointers.key(r) for r in wrecs} and pointers.list_tail_matches(
                scope, slot[0], list(slot[1]), [r["value"] for r in wrecs]):
            unchanged |= fkeys
    stuck = set()
    for rec in found:
        why = None if pointers.key(rec) in unchanged else pointers.unremovable(scope, rec)
        if why:
            p.conflicts.append(why)
            stuck.add(("toml-table", rec["file"], tuple(rec["path"])))
    found = [r for r in found if pointers.key(r) in unchanged
             or ("toml-table", r.get("file"), tuple(r.get("path", ()))) not in stuck]
    freed = pointers.freed_slots(found)
    found_keys = {pointers.key(r) for r in found}
    for rec in want:
        if pointers.key(rec) in found_keys:
            continue
        if rec["kind"] == "toml-table" and ("toml-table", rec["file"], tuple(rec["path"])) in stuck:
            continue  # already reported as unremovable
        why = pointers.blocker(scope, rec, freed)
        if why:
            p.conflicts.append(why)
        else:
            p.ptr_added.append(rec)
    p.ptr_dropped = [r for r in found if pointers.key(r) not in want_keys]
    p.ptr_remove = [r for r in found if pointers.key(r) not in unchanged]
    blocked = want_keys - found_keys - {pointers.key(r) for r in p.ptr_added}
    p.ptr_write = [r for r in want if pointers.key(r) not in blocked
                   and pointers.key(r) not in unchanged]
    # A connector table loome owns but the user extended: rewriting it would
    # drop their keys. (Trust records at a key may belong to different hooks
    # before and after a re-key, so they are not compared.)
    tables = pointers.connector_tables(source, scope)
    connector_kinds = ("toml-table", "json-member")
    wanted_at = {(r["file"], tuple(r["path"])): r for r in want
                 if r["kind"] in connector_kinds and r["path"][0] in tables}
    for rec in found:
        other = wanted_at.get((rec.get("file"), tuple(rec.get("path", ()))))
        if rec["kind"] in connector_kinds and other and pointers.key(rec) not in unchanged:
            extra = pointers.extra_keys(rec["value"], other["value"])
            if extra:
                p.conflicts.append(f"{rec['file']} [{'.'.join(rec['path'])}]: has keys loome "
                                   f"does not write ({', '.join(extra)}); move them out of "
                                   "the connector declaration's table or delete the table")
                _drop_toml(p, rec["file"], rec["path"])
    p.conflicts += pointers.trust_problems(source, scope, uninstall)
    # Never write a TOML file whose simulated result does not parse, even
    # with --skip-conflicts.
    for file, why in pointers.toml_result_problems(scope, p.ptr_remove, p.ptr_write):
        p.conflicts.append(why)
        _drop_toml(p, file, None)
    if not uninstall:
        written = {pointers.key(r) for r in p.ptr_write}
        p.skipped = [r for r in want if pointers.key(r) not in written
                     and pointers.key(r) not in unchanged]


def plan_pointers(code_root: Path, scope: Scope) -> Plan:
    """Plan host pointer updates from an installed tree without touching managed files."""
    p = Plan()
    _plan_pointers(code_root, scope, p, uninstall=False)
    return p


def apply_pointers(scope: Scope, p: Plan, *, uninstall: bool = False) -> None:
    """Apply planned host pointer updates without modifying managed files or the ledger."""
    for rec in p.ptr_remove:
        pointers.remove(scope, rec)
    for rec in p.ptr_write:
        pointers.apply(scope, rec)
    if not uninstall and not p.hooks_only:
        scope.local.mkdir(parents=True, exist_ok=True)
        _record_skipped(scope, p.skipped)


def _drop_toml(p: Plan, file: str, path) -> None:
    def hit(r):
        return (r["kind"] in ("toml-table", "json-member", "toml-key") and r["file"] == file
                and (path is None or list(r["path"]) == list(path)))
    for name in ("ptr_remove", "ptr_write", "ptr_added", "ptr_dropped"):
        setattr(p, name, [r for r in getattr(p, name) if not hit(r)])


# --- applying ---------------------------------------------------------------


def apply_plan(source: Path, scope: Scope, p: Plan, uninstall: bool = False) -> None:
    root = scope.root
    if uninstall and scope.kind == "user" and p.trigger_removals:
        trees = [source] if source.resolve() == root.resolve() else [source, root]
        trig_res = pointers.uninstall_triggers(scope, trees)
        for err in trig_res.get("errors") or ():
            p.notes.append(f"trigger cleanup error: {err}")
    for rel, src, exe, _reason in p.writes:
        write_atomic(root / rel, src.read_bytes(), executable=exe)
    for rel, exe in p.chmods:
        os.chmod(root / rel, 0o755 if exe else 0o644)
    for rel, src in p.user_creates:
        write_atomic(root / rel, src.read_bytes())
    for rel in p.deletes:
        (root / rel).unlink()
        rmdir_empty((root / rel).parent, root)
    apply_pointers(scope, p, uninstall=uninstall)

    record = scope.local / SOURCE_RECORD
    if uninstall:
        record.unlink(missing_ok=True)
        (scope.local / SKIPPED_RECORD).unlink(missing_ok=True)
        if scope.local.is_dir():
            rmdir_empty(scope.local, root)
        leftovers = [r for r, e in p.ledger["files"].items() if e.get("owner") == "loome"]
        if not leftovers:
            if scope.ledger.exists():
                scope.ledger.unlink()
            rmdir_empty(root, scope.host)
            return
    else:
        write_atomic(record, dump_json({"path": str(source.resolve())}))
    ledger_mod.save(scope, p.ledger)


def skipped_pointers(scope: Scope) -> set:
    """Pointer keys the last install left out on request (--skip-conflicts); doctor warns about them."""
    try:
        data = json.loads((scope.local / SKIPPED_RECORD).read_text(encoding="utf-8"))
        return {tuple(tuple(kv) for kv in item) for item in data}
    except (OSError, ValueError, TypeError):
        return set()


def _record_skipped(scope: Scope, skipped: list) -> None:
    path = scope.local / SKIPPED_RECORD
    if not skipped:
        path.unlink(missing_ok=True)
        return
    data = dump_json(sorted([list(kv) for kv in pointers.key(r)] for r in skipped))
    if not path.is_file() or path.read_bytes() != data:
        write_atomic(path, data)


# --- entry points -----------------------------------------------------------


def check_source(source: Path, scope: Scope) -> None:
    if (source / LEDGER_NAME).exists():
        raise LoomeError("install must run from a loome source checkout, not an installed copy")
    if not (source / "install" / "loome.py").is_file():
        raise LoomeError(f"{source} does not look like a loome source checkout")
    if scope.root.resolve() == source.resolve():
        raise LoomeError("the install root cannot be the source checkout itself")


def report(p: Plan, out) -> None:
    for rel, _src, _exe, reason in p.writes:
        print(f"  {reason:8} {rel}", file=out)
    for rel, exe in p.chmods:
        print(f"  chmod    {rel} ({'+x' if exe else '-x'})", file=out)
    for rel in p.deletes:
        print(f"  delete   {rel}", file=out)
    for rel, _src in p.user_creates:
        print(f"  create   {rel} (user-owned)", file=out)
    for rec in p.ptr_added:
        print(f"  pointer  + {pointers.describe(rec)}", file=out)
    for rec in p.ptr_dropped:
        print(f"  pointer  - {pointers.describe(rec)}", file=out)
    for rec in p.trigger_removals:
        print(f"  trigger  - {rec['label']} ({rec['path']})", file=out)


def run(source: Path, scope: Scope, *, skip_conflicts: bool, dry_run: bool,
        uninstall: bool, out, hooks_only: bool = False) -> int:
    check_source(source, scope)
    if hooks_only and skip_conflicts:
        raise LoomeError("--hooks-only cannot be combined with --skip-conflicts")
    verb = "uninstall" if uninstall else "install"
    if (uninstall and ledger_mod.load(scope) is None
            and not pointers.discover(scope, [source])
            and not (scope.kind == "user" and pointers.discover_triggers(scope, [source]))):
        print(f"nothing to uninstall at {scope.root}", file=out)
        return EXIT_OK
    p = plan(source, scope, uninstall=uninstall, hooks_only=hooks_only)
    print(f"{verb}: {scope.label()}", file=out)
    if hooks_only:
        print("Upgrading managed code and ledger. Host changes are limited to hooks and trust.", file=out)
        for n in p.notes:
            print(f"  note     {n}", file=out)
    if p.conflicts:
        print(f"{len(p.conflicts)} conflict(s):", file=out)
        for c in p.conflicts:
            print(f"  CONFLICT {c}", file=out)
        if not skip_conflicts:
            if hooks_only:
                print("Hook upgrade blocked. Nothing changed. Resolve the conflicts and rerun install --user --hooks-only.",
                      file=out)
                return EXIT_BLOCKED
            print(f"{verb} blocked; nothing was changed. Resolve the conflicts, or rerun "
                  "with --skip-conflicts to leave them in place.", file=out)
            return EXIT_BLOCKED
    if dry_run:
        print(f"dry run: {p.changes()} change(s)", file=out)
        report(p, out)
        if hooks_only:
            print("Hook upgrade dry run passed. Nothing changed.", file=out)
        return EXIT_PARTIAL if p.conflicts else EXIT_OK
    apply_plan(source, scope, p, uninstall=uninstall)
    print(f"{p.changes()} change(s)", file=out)
    report(p, out)
    if hooks_only:
        print("Managed code and host hooks updated.", file=out)
        return EXIT_OK
    for n in p.notes:
        print(f"  note     {n}", file=out)
    if p.conflicts:
        print(f"{verb} applied; {len(p.conflicts)} conflict(s) left in place (listed above).",
              file=out)
        return EXIT_PARTIAL
    return EXIT_OK
