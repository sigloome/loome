#!/usr/bin/env python3
"""Idempotent migration that assigns lifecycle `stage` to unstaged decisions.

Rules per unstaged decision (records that already have `stage` are untouched):
1. If `repos`/`scopes` carry branch refs, use `model.derive_stage`.
2. Else if linked `ships_in` to a `release` record, or linked `applies_to` a
   released/completed iteration, assign `online`.
3. Else if linked `applies_to` an iteration in phase `prototype`, assign `prototype`.
4. Else assign `--default-stage` (default `dev`).

Supports both SQLite `.db` stores and `.loome.jsonl` exports. Python stdlib only.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import loome_data  # noqa: E402
import model  # noqa: E402
import ops  # noqa: E402

ONLINE_STATUSES = frozenset(("released", "done"))
ONLINE_PHASES = frozenset(("released", "completed"))


def infer_stage(db, rec: dict, links: list[dict], default_stage: str = "dev") -> str:
    """Determine the stage for an unstaged decision record."""
    data = ops.head_data(db, rec)
    derived = model.derive_stage(rec["kind"], data)
    if derived is not None:
        return derived

    ident = rec["id"]
    linked_targets = [e for e in links if e["src"] == ident]
    for e in linked_targets:
        if e["rel"] == "ships_in":
            dst = db.get_record(e["dst"])
            if dst and dst["kind"] == "release":
                return "online"

    wi_stages: set[str] = set()
    for e in linked_targets:
        if e["rel"] == "applies_to":
            dst = db.get_record(e["dst"])
            seen: set[str] = set()
            stage_found = None
            while dst and dst["kind"] == "work_item" and dst["id"] not in seen:
                seen.add(dst["id"])
                wi_data = ops.head_data(db, dst)
                if wi_data.get("status") in ONLINE_STATUSES or wi_data.get("phase") in ONLINE_PHASES:
                    stage_found = "online"
                    break
                if wi_data.get("phase") == "prototype":
                    stage_found = "prototype"
                    break
                parent_id = wi_data.get("parent")
                dst = db.get_record(parent_id) if parent_id else None
            if seen:
                wi_stages.add(stage_found or default_stage)
    if "online" in wi_stages:
        return "online"
    if "prototype" in wi_stages and len(wi_stages) == 1:
        return "prototype"
    return default_stage


def migrate(db, *, project: str | None = None, default_stage: str = "dev",
            dry_run: bool = False) -> dict:
    """Assign `stage` to every unstaged decision in `db` (optionally scoped to `project`)."""
    if default_stage not in model.STAGES:
        raise model.ModelError("invalid", f"default_stage must be one of {', '.join(model.STAGES)}")
    links = ops.present_links(db)
    report = {
        "dry_run": dry_run,
        "project": project,
        "checked": 0,
        "already_staged": 0,
        "updated": 0,
        "by_stage": {s: 0 for s in model.STAGES},
    }
    for rec in db.records("decision"):
        data = ops.head_data(db, rec)
        if project and project != data.get("project") and project not in data.get("projects", []):
            continue
        report["checked"] += 1
        if data.get("stage") is not None:
            report["already_staged"] += 1
            continue
        if db.conflicts(rec["id"]):
            raise model.ModelError(
                "conflict",
                f"{rec['id']} has unresolved merge conflicts; run `resolve` before migrating",
            )
        target = infer_stage(db, rec, links, default_stage=default_stage)
        model.validate(rec["kind"], {**data, "stage": target}, allow_legacy_decided_by=data.get("decided_by"))
        report["by_stage"][target] += 1
        if not dry_run:
            ops.update(db, rec["id"], {"stage": target}, None)
        report["updated"] += 1
    return report


def run_cli(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Assign lifecycle stage to unstaged decisions (idempotent).")
    ap.add_argument("--db", required=True, help="path to .loome.db or .loome.jsonl")
    ap.add_argument("--project", help="only migrate decisions belonging to this project slug")
    ap.add_argument("--default-stage", choices=model.STAGES, default="dev")
    ap.add_argument("--backup", help="backup file path written before applying changes")
    ap.add_argument("--dry-run", action="store_true", help="compute changes without writing")
    args = ap.parse_args(argv)

    path = Path(args.db).expanduser().resolve()
    if not path.is_file():
        print(json.dumps({"ok": False, "error": f"file not found: {path}"}), file=sys.stderr)
        return 1

    backup_path = Path(args.backup).expanduser().resolve() if args.backup else None
    if backup_path is not None and backup_path == path:
        print(json.dumps({"ok": False, "error": "--backup must not equal --db"}), file=sys.stderr)
        return 1

    db = None
    try:
        adapter = loome_data.load_adapter()
        is_export = not adapter.is_store_file(path)
        db = (loome_data.load_export(adapter, path) if is_export
              else adapter.open_store(path, readonly=args.dry_run))

        if args.dry_run:
            with db.tx(dry_run=True):
                report = migrate(db, project=args.project, default_stage=args.default_stage, dry_run=True)
            print(json.dumps({"ok": True, "data": report}, ensure_ascii=False))
            return 0

        # Validate and count changes before creating a backup or writing.
        with db.tx(dry_run=True):
            preview = migrate(db, project=args.project, default_stage=args.default_stage, dry_run=True)

        backup_written = None
        if preview["updated"] > 0 and backup_path is not None:
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup_path)
            backup_written = str(backup_path)

        with db.tx(dry_run=False):
            report = migrate(db, project=args.project, default_stage=args.default_stage, dry_run=False)
        if backup_written:
            report["backup"] = backup_written
        if is_export and report["updated"] > 0:
            loome_data.write_export(db, path)

        print(json.dumps({"ok": True, "data": report}, ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001 - return structured CLI error
        code = getattr(exc, "code", "error")
        print(json.dumps({"ok": False, "error": {"code": code, "message": str(exc)}}, ensure_ascii=False),
              file=sys.stderr)
        return 1
    finally:
        if db is not None and hasattr(db, "close"):
            db.close()


if __name__ == "__main__":
    sys.exit(run_cli())
