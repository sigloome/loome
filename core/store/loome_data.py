#!/usr/bin/env python3
"""loome data: the agent-facing CLI for project data.

stdout carries one JSON envelope: {"schema": 1, "ok": true, "data": ..., "warnings": []}
or {"schema": 1, "ok": false, "error": {"code", "message", ...}}.
Exit codes: 0 ok, 1 error, 2 usage, 3 conflict (stale rev or open merge conflicts).
merge-driver follows git: 0 merged cleanly, 1 conflicts left to resolve.

Python standard library only. The storage backend is loaded from the adapter
named by LOOME_STORE_ADAPTER (default: the only installed store adapter).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shlex
import sys
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

import model  # noqa: E402
import ops  # noqa: E402

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_CONFLICT = 0, 1, 2, 3


class UsageError(Exception):
    pass


class EnvelopeParser(argparse.ArgumentParser):
    """Usage errors also come out as one JSON envelope on stdout."""

    def error(self, message):
        emit({"schema": 1, "ok": False, "error": {"code": "usage", "message": message}})
        raise SystemExit(EXIT_USAGE)


def store_adapters() -> list[str]:
    root = LOOME_ROOT / "adapters"
    return sorted(p.parent.parent.name for p in root.glob("*/store/backend.py"))


def load_adapter():
    name = os.environ.get("LOOME_STORE_ADAPTER")
    if not name:
        # With no explicit choice, use the one installed store adapter.
        found = store_adapters()
        if len(found) != 1:
            raise UsageError(f"set LOOME_STORE_ADAPTER to one of: {', '.join(found) or '(none installed)'}")
        name = found[0]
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
    for name in ("title", "status", "project", "parent", "type", "scope", "stage", "visibility"):
        value = getattr(args, name, None)
        if value is not None:
            data[name] = value
    repos = getattr(args, "repo", None)
    if repos:
        data["repos"] = list(repos)
    origin = getattr(args, "origin", None)
    if origin is not None:
        data["decision_origin"] = origin
    return data


def select_fields(obj, fields):
    if not fields:
        return obj
    keys = [f.strip() for f in fields.split(",") if f.strip()]
    def pick(item):
        flat = {**item.get("data", {}), **{k: v for k, v in item.items() if k != "data"}}
        named = {k: flat[k] for k in ("number", "full_number") if k in flat}
        return {**named, **{k: flat.get(k) for k in keys}}
    return [pick(x) for x in obj] if isinstance(obj, list) else pick(obj)


BRIEF_CLIP = 100


def non_negative(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def output_args(p) -> None:
    """Flags that shape the output, so that callers never need a pipe or a script."""
    g = p.add_mutually_exclusive_group()
    g.add_argument("--fields", help="comma-separated keys to keep")
    g.add_argument("--brief", action="store_true",
                   help="compact records: number (the alias if it has none), status, date, title, text, revised_by")
    p.add_argument("--clip", type=non_negative, metavar="N",
                   help=f"brief form with title and text cut to N characters "
                        f"(default {BRIEF_CLIP}; 0: whole)")


def brief_clip(args) -> int | None:
    """The clip length when the brief form was asked for (--brief or --clip), else None."""
    if not args.brief and args.clip is None:
        return None
    if args.fields:
        raise UsageError("--fields cannot be combined with --brief or --clip")
    return BRIEF_CLIP if args.clip is None else args.clip


def get_one(db, ref: str, args) -> dict:
    ident = ops.resolve(db, ref)
    clip = brief_clip(args)
    if clip is not None:
        return ops.brief(ops.view_marked(db, ident), clip)
    rec = ops.view(db, db.get_record(ident))
    return select_fields(rec, args.fields) if args.fields else {**rec, "links": ops.links_of(db, ident)}


def get_records(db, args, warnings: list[str]):
    """One ref: that record. Several: a list in the order given; a ref that matches
    nothing becomes an error entry, so one typo does not lose the other records."""
    if len(args.refs) == 1:
        return get_one(db, args.refs[0], args)
    out, failures = [], []
    for ref in args.refs:
        try:
            out.append(get_one(db, ref, args))
        except model.ModelError as exc:
            failures.append(exc)
            out.append({"ref": ref, "error": exc.code, "message": str(exc)})
            warnings.append(str(exc))
    if len(failures) == len(args.refs):
        raise failures[0]
    return out


def query_records(db, args, warnings: list[str]):
    out = ops.query(db, kind=args.kind, project=args.project, status=args.status, linked=args.linked,
                    rel=args.rel, path=args.path, text=args.text,
                    include_superseded=args.include_superseded, repo=args.repo,
                    type_=args.type, decision_scope=args.scope, decision_origin=args.origin, stage=args.stage,
                    branch=args.branch, visibility=args.visibility, parent=args.parent)
    total = len(out)
    folded_ai: list[dict] = []
    if (args.kind == "decision" or args.scope is not None or args.origin is not None
            or args.type in model.DECISION_TYPES):
        out = ops.rank_decisions_by_origin(out)
        if args.limit:
            selected = ops.select_decisions_for_context(out[args.offset:], limit=args.limit)
            out = selected["kept"]
            folded_ai = selected["folded"]
        else:
            out = out[args.offset:]
    else:
        out = out[args.offset:]
        if args.limit:
            out = out[:args.limit]
    if len(out) < total:
        msg = (f"showing {len(out)} of {total} matching records "
               "(--offset and --limit page through them)")
        if folded_ai:
            msg += f"; folded {len(folded_ai)} ai_recommended decision(s)"
        warnings.append(msg)
    clip = brief_clip(args)
    if clip is not None:
        return [ops.brief(item, clip) for item in out]
    return select_fields(out, args.fields)


def build_parser() -> argparse.ArgumentParser:
    p = EnvelopeParser(prog="loome data", description="Query and write loome project data.")
    p.add_argument("--db", help="database path (default: <state root>/data/loome.db)")
    p.add_argument("--no-sync", action="store_true", help="skip automatic records pull before read")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create the local data store")

    a = sub.add_parser("add", help="add a record")
    a.add_argument("kind", choices=sorted(model.KINDS))
    a.add_argument("--title")
    a.add_argument("--status")
    a.add_argument("--project")
    a.add_argument("--parent", help="parent work_item ID")
    a.add_argument("--type", choices=(*model.DECISION_TYPES, *model.WORK_ITEM_TYPES),
                   help="decision type (product, technical, process) or work_item type "
                        "(epic, feature, bug, improvement, chore, task)")
    a.add_argument("--visibility", choices=model.WORK_ITEM_VISIBILITIES,
                   help="work_item visibility: private or shared")
    a.add_argument("--scope", choices=model.DECISION_SCOPES, help="decision scope: loome, project or person")
    a.add_argument("--origin", choices=model.DECISION_ORIGINS,
                   help="decision origin: user_override, user_authored or ai_recommended")
    a.add_argument("--repo", action="append", help="affected business repo by registry name (repeatable)")
    a.add_argument("--stage", choices=model.STAGES, help="lifecycle stage (prototype, dev, online)")
    a.add_argument("--data", help="JSON object, '-' for stdin, or @file")
    a.add_argument("--set", action="append", metavar="KEY=VALUE")
    id_grp = a.add_mutually_exclusive_group()
    id_grp.add_argument("--id", dest="ident", help="explicit record ID (<prefix>-<uuid>)")
    id_grp.add_argument("--key", help="deterministic key for a UUIDv5 ID (converges across machines)")
    a.add_argument("--op-id", help="idempotency key")
    a.add_argument("--dry-run", action="store_true")

    u = sub.add_parser("update", help="change a record (new version)")
    u.add_argument("ref")
    u.add_argument("--expect-rev", type=int, help="fail with exit 3 unless the record is at this rev")
    u.add_argument("--title")
    u.add_argument("--status")
    u.add_argument("--project")
    u.add_argument("--parent", help="parent work_item ID")
    u.add_argument("--type", choices=(*model.DECISION_TYPES, *model.WORK_ITEM_TYPES),
                   help="decision type (product, technical, process) or work_item type "
                        "(epic, feature, bug, improvement, chore, task)")
    u.add_argument("--visibility", choices=model.WORK_ITEM_VISIBILITIES,
                   help="work_item visibility: private or shared")
    u.add_argument("--scope", choices=model.DECISION_SCOPES, help="decision scope: loome, project or person")
    u.add_argument("--origin", choices=model.DECISION_ORIGINS,
                   help="decision origin: user_override, user_authored or ai_recommended")
    u.add_argument("--repo", action="append", help="affected business repo by registry name (repeatable)")
    u.add_argument("--stage", choices=model.STAGES, help="lifecycle stage (prototype, dev, online)")
    u.add_argument("--data")
    u.add_argument("--set", action="append", metavar="KEY=VALUE")
    u.add_argument("--replace", action="store_true", help="replace data instead of merging keys")
    u.add_argument("--op-id")
    u.add_argument("--dry-run", action="store_true")

    g = sub.add_parser("get", help="one record with its links, or several records")
    g.add_argument("refs", nargs="+", metavar="ref",
                   help="several give a list; no loop needed")
    g.add_argument("--no-sync", action="store_true", default=argparse.SUPPRESS,
                   help="skip automatic records pull before read")
    output_args(g)

    q = sub.add_parser("q", help="query records")
    q.add_argument("--kind", choices=sorted(model.KINDS))
    q.add_argument("--project")
    q.add_argument("--status")
    q.add_argument("--type", choices=(*model.DECISION_TYPES, *model.WORK_ITEM_TYPES, model.UNTYPED),
                   help=f"decisions or work_items with this type; {model.UNTYPED!r}: unlabelled records")
    q.add_argument("--visibility", choices=model.WORK_ITEM_VISIBILITIES,
                   help="work_items with this visibility (private or shared)")
    q.add_argument("--parent",
                   help=f"work_items whose parent matches this ref ({model.UNTYPED!r}: top-level items)")
    q.add_argument("--scope", choices=model.DECISION_SCOPES, help="decisions with this scope")
    q.add_argument("--origin", choices=(*model.DECISION_ORIGINS, model.UNTYPED),
                   help=f"decisions with this decision_origin; {model.UNTYPED!r}: records without one")
    q.add_argument("--stage", choices=(*model.STAGES, model.UNSTAGED),
                   help=f"records in this lifecycle stage; {model.UNSTAGED!r}: those without one")
    q.add_argument("--linked", help="only records linked to this one")
    q.add_argument("--rel", help="with --linked: only this relation")
    q.add_argument("--path", help="<repo>:<path>; records whose scopes match")
    q.add_argument("--branch", help="records with a version written on this git branch "
                                    "(adds branch_versions: rev, time, device, repo)")
    q.add_argument("--repo", help="records that list this repo in `repos` or have a scope in it")
    q.add_argument("--text", action="append",
                   help="title, body, summary, a check's statement or a decision's question, "
                        "recommendation, decision, user_words or legacy_heading (an imported section's original heading) contains this text (repeatable: records matching any)")
    q.add_argument("--include-superseded", action="store_true")
    q.add_argument("--limit", type=non_negative, default=0, help="at most N records (0: all)")
    q.add_argument("--offset", type=non_negative, default=0, help="skip the first N records")
    q.add_argument("--no-sync", action="store_true", default=argparse.SUPPRESS,
                   help="skip automatic records pull before read")
    output_args(q)

    h = sub.add_parser("history", help="all versions of a record")
    h.add_argument("ref")
    h.add_argument("--no-sync", action="store_true", default=argparse.SUPPRESS,
                   help="skip automatic records pull before read")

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

    im = sub.add_parser("import", help="import records from another format (idempotent)")
    im.add_argument("--from", dest="source_format", required=True,
                    help="importer adapter, e.g. iteration-record")
    im.add_argument("--root", required=True, help="directory to read")
    im.add_argument("--project", required=True, help="project slug to tag records with")
    im.add_argument("--dry-run", action="store_true")

    sm = sub.add_parser("setup-merge", help="register the git merge driver in this clone only")
    sm.add_argument("--repo", default=".", help="work tree (default: current directory)")
    sm.add_argument("--pattern", action="append", help="file pattern (default: *.loome.db, *.loome.jsonl)")
    sm.add_argument("--remove", action="store_true", help="remove the registration")

    sub.add_parser("conflicts", help="list unresolved merge conflicts")
    pr = sub.add_parser("projects", help="list the project slugs the project part names")
    pr.add_argument("--no-sync", action="store_true", default=argparse.SUPPRESS,
                    help="skip automatic records pull before read")

    r = sub.add_parser("resolve", help="settle a merge conflict")
    r.add_argument("ref")
    r.add_argument("--take", choices=("ours", "theirs"))
    r.add_argument("--data")

    e = sub.add_parser("export", help="write a JSONL export to stdout or --out")
    e.add_argument("--out")
    e.add_argument("--include-private", action="store_true")
    part = e.add_mutually_exclusive_group()
    part.add_argument("--user", action="store_true",
                      help="only user data: private kinds (feedback, note), private work_items, "
                           "and records naming no project (what the env repo keeps; implies --include-private)")
    part.add_argument("--project", metavar="SLUG",
                      help="only this project's shared records (what its project repo keeps)")
    e.add_argument("--stable", action="store_true",
                   help="no device or time in the meta line: the same records give the same bytes")
    e.add_argument("--include-telemetry", action="store_true",
                   help="with --user: also include raw unpromoted telemetry work_items")
    return p


def load_export(adapter, path: Path):
    mem = adapter.open_memory()
    with open(path, encoding="utf-8") as fh:
        with mem.tx():
            ops.load_lines(mem, fh)
    return mem


def open_source(adapter, source: str):
    path = Path(source).expanduser()
    if not path.is_file():
        raise UsageError(f"merge source not found: {source}")
    # git hands drivers temporary files without the original name, so the backend sniffs content.
    if adapter.is_store_file(path):
        return adapter.open_store(path, readonly=True)
    return load_export(adapter, path)


def write_export(db, path: Path) -> None:
    # An export written stable (no device or time: a file synced through git) stays stable.
    try:
        with open(path, encoding="utf-8") as fh:
            stable = "at" not in json.loads(fh.readline() or "{}")
    except (OSError, ValueError):
        stable = False
    lines = [json.dumps(x, ensure_ascii=False, sort_keys=True)
             for x in ops.export_lines(db, include_private=True, stable=stable)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_importer(name: str):
    if not name.replace("-", "").replace("_", "").isalnum():
        raise UsageError(f"bad importer name {name!r}")
    path = LOOME_ROOT / "adapters" / name / "store" / "importer.py"
    if not path.is_file():
        found = sorted(p.parent.parent.name for p in (LOOME_ROOT / "adapters").glob("*/store/importer.py"))
        raise UsageError(f"no importer {name!r}; available: {', '.join(found) or '(none)'}")
    spec = importlib.util.spec_from_file_location(f"loome_import_{name.replace('-', '_')}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_git():
    path = LOOME_ROOT / "adapters" / "git" / "store_merge.py"
    spec = importlib.util.spec_from_file_location("loome_git_store_merge", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_records_pull():
    path = LOOME_ROOT / "adapters" / "git" / "records_pull.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("loome_git_records_pull", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def write_report(db, report: dict, target: Path, source: str, mode: str) -> Path | None:
    """Every merge leaves a report for the user to review: summary plus both sides of each conflict."""
    in_driver = mode == "git-driver"
    try:
        directory = load_git().report_dir(target, in_driver)
    except Exception:  # noqa: BLE001 - no git available: keep the report next to the target
        directory = target.parent / "merge-reports"
    conflicts = []
    for c in ops.conflict_details(db):
        if c["id"] not in report["conflicts"]:
            continue
        conflicts.append({**{k: c[k] for k in ("number", "full_number") if k in c},
                          "id": c["id"], "alias": c["alias"],
                          "ours": {k: c["ours"][k] for k in ("rev", "hash", "device", "at", "data")},
                          "theirs": {k: c["theirs"][k] for k in ("rev", "hash", "device", "at", "data")}})
    body = {"schema": 1, "at": model.now(), "mode": mode, "target": str(target), "source": source,
            "summary": {k: report[k] if isinstance(report[k], int) else len(report[k])
                        for k in ("added", "fast_forwarded", "unchanged", "conflicts",
                                  "skipped_private", "versions", "link_events", "open_conflicts")},
            "conflicts": conflicts}
    directory.mkdir(parents=True, exist_ok=True)
    stamp = body["at"].replace(":", "").replace("-", "").replace(".", "")
    path = directory / f"merge-{stamp}-{uuid.uuid4().hex[:6]}.json"
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def summary_line(report: dict, path) -> str:
    s = (f"loome data merge: {len(report['added'])} added, {len(report['fast_forwarded'])} fast-forwarded, "
         f"{len(report['conflicts'])} conflict(s); report: {path}")
    return s


def run(args, adapter) -> tuple[object, list[str], int]:
    warnings: list[str] = []
    if args.cmd == "merge-driver":
        ours, theirs = Path(args.ours), Path(args.theirs)
        db_mode = adapter.is_store_file(ours)
        if db_mode != adapter.is_store_file(theirs):
            raise UsageError("merge-driver: one side is a database and the other an export")
        dst = adapter.open_store(ours) if db_mode else load_export(adapter, ours)
        src = open_source(adapter, str(theirs))
        with dst.tx():
            report = ops.merge(dst, src, include_private=True)
        if not db_mode:
            write_export(dst, ours)
        report["report"] = str(write_report(dst, report, Path.cwd(), "git merge", "git-driver"))
        sys.stderr.write(summary_line(report, report["report"]) + "\n")
        for c in report["conflicts"]:
            sys.stderr.write(f"  conflict: {c} (run `loome data conflicts`, then `resolve`)\n")
        # git shows the driver's stdout in its own output, so the driver prints only the stderr summary.
        return None, warnings, EXIT_ERROR if report["open_conflicts"] else EXIT_OK

    if args.cmd == "setup-merge":
        driver = (f"{shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).resolve()))} "
                  "merge-driver %O %A %B")
        out = load_git().setup(Path(args.repo).expanduser().resolve(), driver, args.pattern, args.remove)
        return out, warnings, EXIT_OK

    db_path = Path(args.db).expanduser() if args.db else default_db_path()
    if args.cmd == "init":
        db = adapter.init(db_path, f"dev-{uuid.uuid4()}")
        return {"db": str(db_path), "device": db.device_id()}, warnings, EXIT_OK

    readonly = args.cmd in ("get", "q", "history", "conflicts", "export", "projects")
    auto_pull_cmd = args.cmd in ("get", "q", "history", "projects")
    export_file = db_path if db_path.is_file() and not adapter.is_store_file(db_path) else None
    if auto_pull_cmd and export_file is None and not getattr(args, "no_sync", False):
        try:
            records_pull = load_records_pull()
            if records_pull is not None:
                _pulled, pull_warnings = records_pull.pull_if_stale(str(db_path))
                warnings.extend(pull_warnings)
        except Exception as exc:  # noqa: BLE001 - auto-pull must never break read commands
            warnings.append(f"records pull skipped: {type(exc).__name__}: {exc}")
    if export_file:
        # A JSONL export (e.g. one git left conflicted) works as a store: loaded in memory,
        # written back after a successful write command.
        db = load_export(adapter, export_file)
    else:
        db = adapter.open_store(db_path, readonly=readonly)
    dry = getattr(args, "dry_run", False)
    with db.tx(dry_run=dry or readonly):
        if args.cmd == "add":
            out = ops.add(db, args.kind, fields_from(args), args.op_id,
                          ident=args.ident, key=args.key)
        elif args.cmd == "update":
            out = ops.update(db, args.ref, fields_from(args), args.expect_rev, args.replace, args.op_id)
        elif args.cmd == "get":
            out = get_records(db, args, warnings)
        elif args.cmd == "q":
            out = query_records(db, args, warnings)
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
            if not dry and (out["added"] or out["fast_forwarded"] or out["conflicts"]
                            or out["versions"] or out["link_events"]):
                out["report"] = str(write_report(db, out, db_path, args.source, "manual"))
        elif args.cmd == "import":
            importer = load_importer(args.source_format)
            parsed = importer.read(Path(args.root).expanduser(), args.project)
            out = ops.import_items(db, parsed, args.project)
            if out["issues"]:
                warnings.append(f"{len(out['issues'])} item(s) could not be mapped cleanly; see data.issues")
        elif args.cmd == "conflicts":
            out = ops.conflict_details(db)
        elif args.cmd == "projects":
            out = ops.project_slugs(db)
        elif args.cmd == "resolve":
            out = ops.resolve_conflict(db, args.ref, args.take, parse_json(args.data, "--data"))
        elif args.cmd == "export":
            part = "user" if args.user else "project" if args.project else None
            lines = [json.dumps(x, ensure_ascii=False, sort_keys=True)
                     for x in ops.export_lines(db, args.include_private or args.user,
                                               ops.selector(db, part, args.project,
                                                            include_telemetry=args.include_telemetry),
                                               args.stable)]
            if args.out:
                body = "\n".join(lines) + "\n"
                target = Path(args.out)
                if target.is_symlink():
                    raise UsageError(f"--out {target} is a symlink; not written through it")
                changed = not target.is_file() or target.read_text(encoding="utf-8") != body
                if changed:  # an unchanged file keeps its time (git and sync see no change)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
                    tmp.write_text(body, encoding="utf-8")
                    os.replace(tmp, target)  # replaces a path, never writes through a link
                out = {"out": args.out, "lines": len(lines), "changed": changed}
            else:
                return "\n".join(lines), warnings, EXIT_OK
        else:  # pragma: no cover - argparse guards this
            raise UsageError(f"unknown command {args.cmd}")
    if export_file and not (dry or readonly):
        write_export(db, export_file)
    if dry:
        warnings.append("dry run: nothing was written")
    return out, warnings, EXIT_OK


def emit(obj) -> None:
    sys.stdout.write(json.dumps(model.lead(obj), ensure_ascii=False) + "\n")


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
    if out is None:  # merge-driver: summary already on stderr
        return code
    if isinstance(out, str):  # raw JSONL export
        sys.stdout.write(out + "\n")
        return code
    emit({"schema": 1, "ok": True, "data": out, "warnings": warnings})
    return code


if __name__ == "__main__":
    sys.exit(main())
