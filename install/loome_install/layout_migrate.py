"""migrate layout: upgrade an install's on-disk layout with backup and human approval.

    loome.py migrate layout [--user | --repo ROOT] [--dry-run] [--approve] [--backup-dir DIR] [--json]

Design: docs/decisions.md (principles-and-process decisions) (2026-11-26):
  "User content produced by the old flow is not touched; layout changes go through
   a separate migration command, which backs up first and needs a person's approval."

Invariants:
  - Always inspects and builds the full migration plan before touching disk.
  - Never mutates anything without explicit approval (interactive y/N prompt on a TTY,
    or `--approve` after reviewing the plan); non-interactive runs without `--approve`
    exit 1 with nothing changed.
  - Always creates and verifies a backup before applying any migration step; there is
    no flag to skip backup. `secrets.env` is never touched or duplicated into backups.
  - User-owned files (`config/`, `local/` data, `user/`, `secrets.env`) are left intact.

Exit codes:
  0  already at current layout, or --dry-run plan shown, or approved + backed up + applied
  1  approval required (or cancelled interactively); nothing changed
  2  cannot run (no ledger, newer/unrecognized schema, bad input, backup or step failure)
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import ledger as ledger_mod
from .common import (
    LEDGER_NAME,
    LOCAL_NAME,
    LoomeError,
    Scope,
    dump_json,
    is_excluded,
    is_ignored,
    repo_root,
    resolve_state_root,
    sha256_file,
    write_atomic,
)

EXIT_OK = 0
EXIT_APPROVAL_REQUIRED = 1
EXIT_ERROR = 2

BACKUP_MANIFEST = "backup-manifest.json"
SKIPPED_BACKUP_NAMES = {"secrets.env"}


@dataclass(frozen=True)
class MigrationStep:
    id: str
    from_schema: int
    to_schema: int
    summary: str
    detect: Callable[[Scope, dict], list[str]]
    apply: Callable[[Scope, dict], dict]


# --- concrete layout migrations ---------------------------------------------


def _normalize_files(scope: Scope, raw: dict) -> list[dict]:
    """Validate and normalize raw['files'] into a sorted list of entry dicts."""
    raw_files = raw.get("files", [])
    if isinstance(raw_files, dict):
        entries = []
        for path in sorted(raw_files):
            meta = raw_files[path]
            if not isinstance(path, str) or not isinstance(meta, dict):
                raise LoomeError(f"{scope.ledger}: invalid file entry for {path!r}")
            entries.append({"path": path, **{k: v for k, v in meta.items() if k != "path"}})
        return entries
    if isinstance(raw_files, list):
        entries = []
        for item in raw_files:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                raise LoomeError(f"{scope.ledger}: invalid file entry in 'files'")
            entries.append(item)
        entries.sort(key=lambda e: e["path"])
        return entries
    raise LoomeError(f"{scope.ledger}: 'files' must be a list or mapping")


def _detect_v1_drop_ledger_pointers(scope: Scope, raw: dict) -> list[str]:
    actions: list[str] = []
    if "pointers" in raw:
        actions.append(
            "remove legacy 'pointers' field from install-ledger.json "
            "(host pointers are stateless; run `install` afterwards to recompute them)"
        )
    schema = raw.get("schema")
    if schema != ledger_mod.SCHEMA:
        actions.append(f"update install-ledger.json schema from {schema!r} to {ledger_mod.SCHEMA}")
    if isinstance(raw.get("files"), dict):
        actions.append("convert install-ledger.json 'files' mapping to sorted entry list")
    if actions:
        # Validate during planning so malformed `files` fails with exit 2 before any backup/write.
        _normalize_files(scope, raw)
    return actions


def _apply_v1_drop_ledger_pointers(scope: Scope, raw: dict) -> dict:
    entries = _normalize_files(scope, raw)
    normalized: dict = {
        "schema": ledger_mod.SCHEMA,
        "source": raw.get("source"),
        "files": entries,
    }
    if raw.get("permission_record"):
        normalized["permission_record"] = True
    write_atomic(scope.ledger, dump_json(normalized))
    return normalized


STEPS: tuple[MigrationStep, ...] = (
    MigrationStep(
        id="v1-drop-ledger-pointers",
        from_schema=0,
        to_schema=ledger_mod.SCHEMA,
        summary="Upgrade legacy pre-stateless-pointers ledger to schema 1",
        detect=_detect_v1_drop_ledger_pointers,
        apply=_apply_v1_drop_ledger_pointers,
    ),
)


# --- planning ---------------------------------------------------------------


def _read_raw_ledger(scope: Scope) -> dict:
    if not scope.ledger.is_file():
        raise LoomeError(f"no install ledger at {scope.ledger}; nothing to migrate")
    try:
        raw = json.loads(scope.ledger.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise LoomeError(f"{scope.ledger}: cannot read ledger JSON ({exc})") from None
    if not isinstance(raw, dict):
        raise LoomeError(f"{scope.ledger}: ledger root must be a JSON object")
    schema = raw.get("schema")
    if schema is not None:
        if isinstance(schema, bool) or not isinstance(schema, int) or schema < 0:
            raise LoomeError(f"{scope.ledger}: invalid schema value {schema!r}")
        if schema > ledger_mod.SCHEMA:
            raise LoomeError(
                f"{scope.ledger}: layout schema {schema} is newer than this loome "
                f"({ledger_mod.SCHEMA}); upgrade loome first"
            )
    return raw


def _default_backup_dir(scope: Scope) -> Path:
    state, _origin = resolve_state_root(scope)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return state / "backups" / f"layout-{stamp}-{os.getpid()}"


def _is_under(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _validate_backup_dir(scope: Scope, backup_dir: Path) -> Path:
    expanded = backup_dir.expanduser()
    # Check symlink on the caller's path BEFORE .resolve() dereferences it.
    if expanded.is_symlink():
        raise LoomeError(f"--backup-dir {expanded} cannot be a symlink")
    resolved = expanded.resolve()
    root = scope.root.resolve()
    local_dir = scope.local.resolve()
    state_dir = resolve_state_root(scope)[0].resolve()
    if resolved == root or resolved in root.parents:
        raise LoomeError(f"--backup-dir {resolved} cannot be the install root or its parent")
    if root in resolved.parents and not (_is_under(resolved, local_dir) or _is_under(resolved, state_dir)):
        raise LoomeError(
            f"--backup-dir {resolved} cannot be inside the install root outside {LOCAL_NAME}/"
        )
    if resolved.exists() and not resolved.is_dir():
        raise LoomeError(f"--backup-dir {resolved} exists and is not a directory")
    if resolved.is_dir() and any(resolved.iterdir()):
        raise LoomeError(f"--backup-dir {resolved} already exists and is not empty")
    # Never place a backup in a git-tracked path where it could be committed.
    probe = resolved
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        git_top = repo_root(probe)
    except LoomeError:
        git_top = None
    if git_top is not None:
        try:
            rel = resolved.relative_to(git_top).as_posix()
        except ValueError:
            rel = None
        if rel and not is_ignored(git_top, f"{rel}/.probe"):
            raise LoomeError(
                f"--backup-dir {resolved} is inside git repo {git_top} and not git-ignored"
            )
    return resolved


def plan(scope: Scope, backup_dir: Path | None = None) -> dict:
    """Inspect scope and return the migration plan without touching disk."""
    raw = _read_raw_ledger(scope)
    pending = []
    for step in STEPS:
        actions = step.detect(scope, raw)
        if actions:
            pending.append({"step": step, "actions": actions})
    if not pending:
        # Verify current ledger actually loads cleanly; never silently ignore unknown breakage.
        ledger_mod.load(scope)
    chosen_backup = _validate_backup_dir(scope, backup_dir or _default_backup_dir(scope))
    return {
        "scope": scope,
        "raw_ledger": raw,
        "current_schema": raw.get("schema"),
        "target_schema": ledger_mod.SCHEMA,
        "pending": pending,
        "backup_dir": chosen_backup,
    }


# --- backup -----------------------------------------------------------------


def create_backup(scope: Scope, backup_dir: Path, raw_ledger: dict, step_ids: list[str]) -> dict:
    """Copy the install tree into backup_dir (mode 0700) and verify before returning."""
    backup_dir = _validate_backup_dir(scope, backup_dir)
    root = scope.root.resolve()
    try:
        ledger_sha = sha256_file(scope.ledger)
        backup_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(backup_dir, 0o700)
        install_copy = backup_dir / "install"
        install_copy.mkdir(mode=0o700)

        skipped: list[str] = []
        count = 0
        state_backups = (resolve_state_root(scope)[0] / "backups").resolve()
        pruned_dirs = {backup_dir, (root / LOCAL_NAME / "backups").resolve(), state_backups}

        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            cur = Path(dirpath).resolve()
            rel_dir = cur.relative_to(root)
            kept_dirs = []
            for d in sorted(dirnames):
                child = (cur / d).resolve()
                rel_child = (rel_dir / d) if rel_dir != Path(".") else Path(d)
                if child in pruned_dirs:
                    skipped.append(rel_child.as_posix() + "/")
                    continue
                if is_excluded(rel_child):
                    continue
                dest_d = install_copy / rel_child
                if (cur / d).is_symlink():
                    dest_d.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(os.readlink(cur / d), dest_d)
                    count += 1
                    continue
                dest_d.mkdir(parents=True, exist_ok=True)
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                rel_file = (rel_dir / fname) if rel_dir != Path(".") else Path(fname)
                if is_excluded(rel_file):
                    continue
                if fname in SKIPPED_BACKUP_NAMES:
                    skipped.append(rel_file.as_posix())
                    continue
                src_f = cur / fname
                dst_f = install_copy / rel_file
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                if src_f.is_symlink():
                    os.symlink(os.readlink(src_f), dst_f)
                else:
                    shutil.copy2(src_f, dst_f)
                count += 1

        manifest = {
            "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "scope": scope.kind,
            "root": str(root),
            "from_schema": raw_ledger.get("schema"),
            "target_schema": ledger_mod.SCHEMA,
            "steps": list(step_ids),
            "backed_up_files": count,
            "skipped": sorted(set(skipped)),
            "ledger_sha256": ledger_sha,
        }
        manifest_path = backup_dir / BACKUP_MANIFEST
        write_atomic(manifest_path, dump_json(manifest), mode=0o600)

        backed_ledger = install_copy / LEDGER_NAME
        if not manifest_path.is_file() or not backed_ledger.is_file():
            raise LoomeError(f"backup verification failed at {backup_dir}; nothing was migrated")
        if sha256_file(backed_ledger) != ledger_sha:
            raise LoomeError(f"backup ledger checksum mismatch at {backup_dir}; nothing was migrated")
        return manifest
    except LoomeError:
        raise
    except (OSError, shutil.Error) as exc:
        raise LoomeError(f"backup failed at {backup_dir}: {exc}; nothing was migrated") from None


# --- entrypoint -------------------------------------------------------------


def _plan_payload(info: dict, status: str, backup: Path | None = None,
                  applied: list[str] | None = None) -> dict:
    return {
        "scope": info["scope"].kind,
        "root": str(info["scope"].root),
        "current_schema": info["current_schema"],
        "target_schema": info["target_schema"],
        "status": status,
        "steps": [
            {"id": item["step"].id, "summary": item["step"].summary, "actions": item["actions"]}
            for item in info["pending"]
        ],
        "planned_backup": str(info["backup_dir"]),
        "backup": str(backup) if backup is not None else None,
        "applied": applied or [],
    }


def _print_plan(info: dict, out) -> None:
    scope = info["scope"]
    print(f"loome migrate layout: {scope.label()}", file=out)
    print(f"  current schema: {info['current_schema']} -> target schema: {info['target_schema']}",
          file=out)
    print(f"  backup path:    {info['backup_dir']}", file=out)
    print(f"  planned steps ({len(info['pending'])}):", file=out)
    for item in info["pending"]:
        step = item["step"]
        print(f"    - {step.id}: {step.summary}", file=out)
        for act in item["actions"]:
            print(f"        * {act}", file=out)


def run(scope: Scope, *, dry_run: bool, approve: bool, backup_dir: Path | None,
        as_json: bool, out, confirm: Callable[[str], bool] | None = None) -> int:
    info = plan(scope, backup_dir=backup_dir)
    if not info["pending"]:
        if as_json:
            print(json.dumps(_plan_payload(info, "up-to-date"), indent=2, ensure_ascii=False),
                  file=out)
        else:
            print(f"loome migrate layout: {scope.label()} is already at current layout "
                  f"(schema {ledger_mod.SCHEMA}); no migration needed", file=out)
        return EXIT_OK

    if dry_run:
        if as_json:
            print(json.dumps(_plan_payload(info, "dry-run"), indent=2, ensure_ascii=False),
                  file=out)
        else:
            _print_plan(info, out)
            print("dry run: nothing was backed up or changed. Rerun with --approve to apply.",
                  file=out)
        return EXIT_OK

    approved = approve
    if not approved:
        if confirm is not None:
            approved = bool(confirm(f"Back up to {info['backup_dir']} and apply layout migration?"))
        elif not as_json and sys.stdin.isatty():
            _print_plan(info, out)
            out.write(f"Back up to {info['backup_dir']} and apply layout migration? [y/N]: ")
            out.flush()
            answer = sys.stdin.readline().strip().lower()
            approved = answer in ("y", "yes")
            if not approved:
                print("loome migrate layout: cancelled; nothing was changed.", file=out)
                return EXIT_APPROVAL_REQUIRED
        else:
            if as_json:
                print(json.dumps(_plan_payload(info, "approval-required"), indent=2,
                                 ensure_ascii=False), file=out)
            else:
                _print_plan(info, out)
                print("loome migrate layout: approval required; review the plan and rerun with "
                      "--approve (nothing was changed).", file=out)
            return EXIT_APPROVAL_REQUIRED

    if not approved:
        if as_json:
            print(json.dumps(_plan_payload(info, "cancelled"), indent=2, ensure_ascii=False),
                  file=out)
        else:
            print("loome migrate layout: cancelled; nothing was changed.", file=out)
        return EXIT_APPROVAL_REQUIRED

    step_ids = [item["step"].id for item in info["pending"]]
    bdir = info["backup_dir"]
    create_backup(scope, bdir, info["raw_ledger"], step_ids)

    raw = info["raw_ledger"]
    applied: list[str] = []
    for item in info["pending"]:
        step = item["step"]
        try:
            raw = step.apply(scope, raw)
            applied.append(step.id)
        except Exception as exc:  # noqa: BLE001
            raise LoomeError(
                f"layout migration failed at step {step.id}: {exc} (backup kept at {bdir})"
            ) from None

    # Confirm the resulting install ledger loads cleanly with current loome.
    try:
        ledger_mod.load(scope)
    except LoomeError as exc:
        raise LoomeError(
            f"migrated ledger failed verification: {exc} (backup kept at {bdir})"
        ) from None

    if as_json:
        print(json.dumps(_plan_payload(info, "applied", backup=bdir, applied=applied),
                         indent=2, ensure_ascii=False), file=out)
    else:
        print(f"loome migrate layout: {scope.label()} migrated to schema {ledger_mod.SCHEMA}",
              file=out)
        print(f"  backup:  {bdir}", file=out)
        print(f"  applied: {', '.join(applied)}", file=out)
        print("next: run `install` from your loome source checkout to refresh stateless pointers, "
              "then `doctor`.", file=out)
    return EXIT_OK
