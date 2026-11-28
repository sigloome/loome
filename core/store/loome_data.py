#!/usr/bin/env python3
"""loome data: the agent-facing CLI for project data.

stdout carries one JSON envelope: {"schema": 1, "ok": true, "data": ..., "warnings": []}
or {"schema": 1, "ok": false, "error": {"code", "message", ...}}.
Exit codes: 0 ok, 1 error, 2 usage, 3 conflict (stale rev or open merge conflicts).
merge-driver follows git: 0 merged cleanly, 1 conflicts left to resolve.

Python standard library only. The storage backend is loaded from the adapter
named by LOOME_STORE_ADAPTER (default: the first-version adapter, see README).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

import model  # noqa: E402
import ops  # noqa: E402

DEFAULT_ADAPTER = "sqlite"
EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_CONFLICT = 0, 1, 2, 3


class UsageError(Exception):
    pass


def load_adapter():
    name = os.environ.get("LOOME_STORE_ADAPTER", DEFAULT_ADAPTER)
    if not name.replace("-", "").replace("_", "").isalnum():
        raise UsageError(f"bad adapter name {name!r}")
    path = LOOME_ROOT / "adapters" / name / "store" / "backend.py"
    if not path.is_file():
        raise UsageError(f"store adapter {name!r} not found at {path}")
    spec = importlib.util.spec_from_file_location(f"loome_store_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def default_db_path() -> Path:
    env = os.environ.get("LOOME_DATA_DB")
    if env:
        return Path(env).expanduser()
    sys.path.insert(0, str(LOOME_ROOT / "install"))
    from loome_install.common import active_scope, resolve_state_root  # noqa: E402
    scope = active_scope(Path.cwd())
    if scope is None:
        raise UsageError("no loome install found; pass --db or set LOOME_DATA_DB")
    root, _ = resolve_state_root(scope)
    return root / "data" / "loome.db"


def parse_json(text: str | None, what: str):
    if text is None:
        return None
    if text == "-":
        text = sys.stdin.read()
    elif text.startswith("@"):
        text = Path(text[1:]).read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except ValueError as exc:
        raise UsageError(f"{what} is not valid JSON: {exc}") from exc


def fields_from(args) -> dict:
    data = parse_json(getattr(args, "data", None), "--data") or {}
    if not isinstance(data, dict):
        raise UsageError("--data must be a JSON object")
    for item in getattr(args, "set", None) or []:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise UsageError(f"--set expects key=value, got {item!r}")
        try:
            data[key] = json.loads(value)
        except ValueError:
            data[key] = value
    for name in ("title", "status", "project", "parent"):
        value = getattr(args, name, None)
        if value is not None:
            data[name] = value
    return data


def select_fields(obj, fields):
    if not fields:
        return obj
    keys = [f.strip() for f in fields.split(",") if f.strip()]
    def pick(item):
        flat = {**item.get("data", {}), **{k: v for k, v in item.items() if k != "data"}}
        return {k: flat.get(k) for k in keys}
    return [pick(x) for x in obj] if isinstance(obj, list) else pick(obj)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="loome data", description="Query and write loome project data.")
    p.add_argument("--db", help="database path (default: <state root>/data/loome.db)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create the local data store")

    a = sub.add_parser("add", help="add a record")
    a.add_argument("kind", choices=sorted(model.KINDS))
    a.add_argument("--title")
    a.add_argument("--status")
    a.add_argument("--project")
    a.add_argument("--parent", help="iteration of a task")
    a.add_argument("--data", help="JSON object, '-' for stdin, or @file")
    a.add_argument("--set", action="append", metavar="KEY=VALUE")
    a.add_argument("--op-id", help="idempotency key")
    a.add_argument("--dry-run", action="store_true")

    u = sub.add_parser("update", help="change a record (new version)")
    u.add_argument("ref")
    u.add_argument("--expect-rev", type=int, help="fail with exit 3 unless the record is at this rev")
    u.add_argument("--title")
    u.add_argument("--status")
    u.add_argument("--project")
    u.add_argument("--parent")
    u.add_argument("--data")
    u.add_argument("--set", action="append", metavar="KEY=VALUE")
    u.add_argument("--replace", action="store_true", help="replace data instead of merging keys")
    u.add_argument("--op-id")
    u.add_argument("--dry-run", action="store_true")

    g = sub.add_parser("get", help="one record with its links")
    g.add_argument("ref")
    g.add_argument("--fields")

    q = sub.add_parser("q", help="query records")
    q.add_argument("--kind", choices=sorted(model.KINDS))
    q.add_argument("--project")
    q.add_argument("--status")
    q.add_argument("--linked", help="only records linked to this one")
    q.add_argument("--rel", help="with --linked: only this relation")
    q.add_argument("--path", help="<repo>:<path>; records whose scopes match")
    q.add_argument("--text")
    q.add_argument("--include-superseded", action="store_true")
    q.add_argument("--fields")

    h = sub.add_parser("history", help="all versions of a record")
    h.add_argument("ref")

    for name, help_ in (("link", "add a link"), ("unlink", "remove a link")):
        lp = sub.add_parser(name, help=help_)
        lp.add_argument("src")
        lp.add_argument("rel")
        lp.add_argument("dst")
        lp.add_argument("--dry-run", action="store_true")

    m = sub.add_parser("merge", help="merge another data store (.db) or export (.jsonl) into this one")
    m.add_argument("source")
    m.add_argument("--include-private", action="store_true")
    m.add_argument("--dry-run", action="store_true")

    md = sub.add_parser("merge-driver", help="git merge driver: %%O %%A %%B")
    md.add_argument("ancestor")
    md.add_argument("ours")
    md.add_argument("theirs")

    sub.add_parser("conflicts", help="list unresolved merge conflicts")

    r = sub.add_parser("resolve", help="settle a merge conflict")
    r.add_argument("ref")
    r.add_argument("--take", choices=("ours", "theirs"))
    r.add_argument("--data")

    e = sub.add_parser("export", help="write a JSONL export to stdout or --out")
    e.add_argument("--out")
    e.add_argument("--include-private", action="store_true")
    return p


def open_source(adapter, source: str):
    path = Path(source).expanduser()
    if not path.is_file():
        raise UsageError(f"merge source not found: {source}")
    if path.suffix == ".jsonl":
        mem = adapter.open_memory()
        with open(path, encoding="utf-8") as fh:
            with mem.tx():
                ops.load_lines(mem, fh)
        return mem
    return adapter.open_store(path, readonly=True)


def run(args, adapter) -> tuple[object, list[str], int]:
    warnings: list[str] = []
    if args.cmd == "merge-driver":
        dst = adapter.open_store(Path(args.ours))
        src = adapter.open_store(Path(args.theirs), readonly=True)
        with dst.tx():
            report = ops.merge(dst, src, include_private=True)
        return report, warnings, EXIT_ERROR if report["open_conflicts"] else EXIT_OK

    db_path = Path(args.db).expanduser() if args.db else default_db_path()
    if args.cmd == "init":
        db = adapter.init(db_path, f"dev-{uuid.uuid4()}")
        return {"db": str(db_path), "device": db.device_id()}, warnings, EXIT_OK

    readonly = args.cmd in ("get", "q", "history", "conflicts", "export")
    db = adapter.open_store(db_path, readonly=readonly)
    dry = getattr(args, "dry_run", False)
    with db.tx(dry_run=dry or readonly):
        if args.cmd == "add":
            out = ops.add(db, args.kind, fields_from(args), args.op_id)
        elif args.cmd == "update":
            out = ops.update(db, args.ref, fields_from(args), args.expect_rev, args.replace, args.op_id)
        elif args.cmd == "get":
            ident = ops.resolve(db, args.ref)
            rec = ops.view(db, db.get_record(ident))
            out = select_fields(rec, args.fields) if args.fields else {**rec, "links": ops.links_of(db, ident)}
        elif args.cmd == "q":
            out = select_fields(ops.query(
                db, kind=args.kind, project=args.project, status=args.status, linked=args.linked,
                rel=args.rel, path=args.path, text=args.text,
                include_superseded=args.include_superseded), args.fields)
        elif args.cmd == "history":
            out = ops.history(db, ops.resolve(db, args.ref))
        elif args.cmd in ("link", "unlink"):
            out = ops.link(db, args.src, args.rel, args.dst, remove=args.cmd == "unlink")
        elif args.cmd == "merge":
            src = open_source(adapter, args.source)
            out = ops.merge(db, src, include_private=args.include_private)
            if out["conflicts"]:
                warnings.append(f"{len(out['conflicts'])} record(s) changed on both sides; "
                                "see `conflicts`, settle with `resolve`")
        elif args.cmd == "conflicts":
            out = ops.conflict_details(db)
        elif args.cmd == "resolve":
            out = ops.resolve_conflict(db, args.ref, args.take, parse_json(args.data, "--data"))
        elif args.cmd == "export":
            lines = [json.dumps(x, ensure_ascii=False, sort_keys=True)
                     for x in ops.export_lines(db, args.include_private)]
            if args.out:
                Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
                out = {"out": args.out, "lines": len(lines)}
            else:
                return "\n".join(lines), warnings, EXIT_OK
        else:  # pragma: no cover - argparse guards this
            raise UsageError(f"unknown command {args.cmd}")
    if dry:
        warnings.append("dry run: nothing was written")
    return out, warnings, EXIT_OK


def emit(obj) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else EXIT_OK
    try:
        adapter = load_adapter()
        out, warnings, code = run(args, adapter)
    except UsageError as exc:
        emit({"schema": 1, "ok": False, "error": {"code": "usage", "message": str(exc)}})
        return EXIT_USAGE
    except (model.ModelError, Exception) as exc:  # noqa: BLE001 - every failure becomes an envelope
        code = getattr(exc, "code", "error")
        extra = getattr(exc, "extra", {})
        emit({"schema": 1, "ok": False, "error": {"code": code, "message": str(exc), **extra}})
        return EXIT_CONFLICT if code == "conflict" else EXIT_ERROR
    if isinstance(out, str):  # raw JSONL export
        sys.stdout.write(out + "\n")
        return code
    emit({"schema": 1, "ok": True, "data": out, "warnings": warnings})
    return code


if __name__ == "__main__":
    sys.exit(main())
