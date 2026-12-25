#!/usr/bin/env python3
"""loome decisions: inspect, review, record and prune the decision-capture loop.

stdout carries one JSON envelope: {"schema": 1, "ok": true, "data": ..., "warnings": []}
(except `review --format markdown`). Exit codes: 0 ok, 1 error, 2 usage.

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import ledger as ledger_mod  # noqa: E402
import record as record_mod  # noqa: E402
import review as review_mod  # noqa: E402

EXIT_OK, EXIT_ERROR, EXIT_USAGE = 0, 1, 2


class UsageError(Exception):
    pass


class EnvelopeParser(argparse.ArgumentParser):
    def error(self, message):
        emit({"schema": 1, "ok": False, "error": {"code": "usage", "message": message}})
        raise SystemExit(EXIT_USAGE)


def emit(obj) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")


def resolve_state_root(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("LOOME_STATE_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    sys.path.insert(0, str(LOOME_ROOT / "install"))
    try:
        from loome_install.common import active_scope, resolve_state_root as _rsr  # noqa: PLC0415
        scope = active_scope(Path.cwd())
        if scope is not None:
            return _rsr(scope)[0]
    finally:
        sys.path.pop(0)
    return Path(os.path.expanduser("~")) / ".loome" / "local"


def resolve_db_path(explicit: str | None, state_root: Path) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("LOOME_DATA_DB")
    if env:
        return Path(env).expanduser().resolve()
    return state_root / "data" / "loome.db"


def _parse_links(raw: list[str] | None) -> list[tuple[str, str]]:
    out = []
    for item in raw or []:
        rel, sep, dst = item.partition(":")
        if not sep or not rel or not dst:
            raise UsageError(f"--link expects <rel>:<ref>, got {item!r}")
        out.append((rel, dst))
    return out


def build_parser() -> argparse.ArgumentParser:
    p = EnvelopeParser(prog="loome decisions", description="Decision-capture review and recording.")
    sub = p.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("status", help="pending counts, oldest turn age, and capture metrics")
    st.add_argument("--state-root", help="override state root")
    st.add_argument("--min-count", type=int, default=ledger_mod.DEFAULT_NOTICE_COUNT)
    st.add_argument("--max-age-hours", type=float, default=ledger_mod.DEFAULT_NOTICE_AGE_HOURS)

    rv = sub.add_parser("review", help="build the pending decision review bundle (paired Q+A, dedupe hints, doc audit)")
    rv.add_argument("--state-root", help="override state root")
    rv.add_argument("--db", help="override data store path")
    rv.add_argument("--all-scopes", action="store_true", help="include turns from repos outside loome/project/business")
    rv.add_argument("--format", choices=("json", "markdown"), default="json")

    rc = sub.add_parser("record", help="record one confirmed decision, copying verbatim user_words from the ledger by ID")
    rc.add_argument("--state-root", help="override state root")
    rc.add_argument("--db", help="override data store path")
    rc.add_argument("--ledger-id", action="append", required=True, metavar="ID",
                    help="capture ledger entry ID to copy verbatim user_words from (repeatable)")
    rc.add_argument("--target", choices=("store",), default="store", help="deprecated: records always go to the data store")
    rc.add_argument("--type", choices=record_mod.DECISION_TYPES)
    rc.add_argument("--scope", choices=record_mod.DECISION_SCOPES)
    rc.add_argument("--title")
    rc.add_argument("--decision", help="summary of the confirmed decision")
    rc.add_argument("--question", help="the question answered")
    rc.add_argument("--recommendation", help="the agent recommendation, if any")
    rc.add_argument("--project", help="project slug (for scope=project records; scope=loome records always get project loome)")
    rc.add_argument("--repo", action="append", help="affected business repo by registry name (repeatable)")
    rc.add_argument("--decided-by", default="user")
    rc.add_argument("--origin", choices=record_mod.DECISION_ORIGINS,
                    help="decision origin: user_override (replaced AI recommendation), "
                         "user_authored (user-initiated), or ai_recommended (accepted AI default)")
    rc.add_argument("--link", action="append", metavar="REL:REF", help="store link e.g. applies_to:WI-1234abcd")
    rc.add_argument("--append-verbatim", metavar="REF",
                    help="append the ledger quote to an existing decision record's user_words instead of adding a record")
    rc.add_argument("--dry-run", action="store_true")

    mk = sub.add_parser("mark-reviewed", help="advance the review cursor for ledger IDs without recording")
    mk.add_argument("ids", nargs="+", metavar="LEDGER_ID")
    mk.add_argument("--state-root", help="override state root")
    mk.add_argument("--outcome", choices=("already_recorded", "non_decision", "skipped"), default="non_decision")

    mn = sub.add_parser("mark-noise", help="batch-mark unreviewed machine/autopilot/noise user turns as non_decision")
    mn.add_argument("--state-root", help="override state root")
    mn.add_argument("--days", type=int, default=ledger_mod.RETENTION_DAYS)
    mn.add_argument("--dry-run", action="store_true")

    pr = sub.add_parser("prune", help="drop capture ledger entries older than retention days (default 90)")
    pr.add_argument("--state-root", help="override state root")
    pr.add_argument("--days", type=int, default=ledger_mod.RETENTION_DAYS)

    al = sub.add_parser("apply-labels", help="apply an approved JSON batch of (type, scope, repos) labels to decision records")
    al.add_argument("--manifest", required=True, help="JSON file listing {ref | heading, type, scope, repos}")
    al.add_argument("--state-root", help="override state root")
    al.add_argument("--db", help="override data store path")
    al.add_argument("--dry-run", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else EXIT_OK

    warnings: list[str] = []
    try:
        state_root = resolve_state_root(getattr(args, "state_root", None))
        if args.cmd == "apply-labels":
            manifest = json.loads(Path(args.manifest).expanduser().read_text(encoding="utf-8"))
            res = record_mod.apply_labels(resolve_db_path(args.db, state_root), manifest, dry_run=args.dry_run)
            emit({"schema": 1, "ok": True, "data": res, "warnings": warnings})
            return EXIT_OK

        if args.cmd == "status":
            summary = ledger_mod.pending_summary(state_root, min_count=args.min_count,
                                                 max_age_hours=args.max_age_hours)
            metrics = ledger_mod.load_metrics(state_root)
            emit({"schema": 1, "ok": True, "data": {**summary, "metrics": metrics}, "warnings": warnings})
            return EXIT_OK

        if args.cmd == "prune":
            if args.days < 1:
                raise UsageError("--days must be at least 1")
            res = ledger_mod.prune(state_root, retention_days=args.days)
            emit({"schema": 1, "ok": True, "data": res, "warnings": warnings})
            return EXIT_OK

        if args.cmd == "mark-reviewed":
            res = ledger_mod.mark_reviewed(state_root, args.ids)
            if args.outcome == "already_recorded":
                ledger_mod.update_metrics(state_root, already_recorded_in_session=len(res["marked"]))
            elif args.outcome == "skipped":
                ledger_mod.update_metrics(state_root, proposed=len(res["marked"]), skipped=len(res["marked"]))
            emit({"schema": 1, "ok": True, "data": {**res, "outcome": args.outcome}, "warnings": warnings})
            return EXIT_OK

        if args.cmd == "mark-noise":
            if args.days < 1:
                raise UsageError("--days must be at least 1")
            res = ledger_mod.mark_noise_reviewed(state_root, dry_run=args.dry_run, retention_days=args.days)
            emit({"schema": 1, "ok": True, "data": {**res, "outcome": "non_decision"}, "warnings": warnings})
            return EXIT_OK

        if args.cmd == "review":
            db_path = resolve_db_path(args.db, state_root)
            data = review_mod.build_review(
                state_root,
                db_path=db_path,
                include_all_scopes=args.all_scopes,
                retention_days=ledger_mod.retention_days_for(LOOME_ROOT),
            )
            if args.format == "markdown":
                sys.stdout.write(review_mod.format_markdown(data) + "\n")
                return EXIT_OK
            emit({"schema": 1, "ok": True, "data": data, "warnings": warnings})
            return EXIT_OK

        if args.cmd == "record":
            db_path = resolve_db_path(args.db, state_root)
            if args.append_verbatim:
                res = record_mod.append_verbatim(state_root, db_path, ref=args.append_verbatim,
                                                 ledger_ids=args.ledger_id, dry_run=args.dry_run)
            else:
                if not args.type or not args.scope or not args.title or not args.decision:
                    raise UsageError("--type, --scope, --title and --decision are required")
                if args.scope == "project" and not args.project:
                    warnings.append("scope=project recorded without --project; loome sync will route it to the env repo until --project is set")
                res = record_mod.record_to_store(
                    state_root,
                    db_path,
                    ledger_ids=args.ledger_id,
                    decision_type=args.type,
                    decision_scope=args.scope,
                    title=args.title,
                    decision=args.decision,
                    question=args.question,
                    recommendation=args.recommendation,
                    project=args.project,
                    repos=args.repo,
                    decided_by=args.decided_by,
                    decision_origin=args.origin,
                    links=_parse_links(args.link),
                    dry_run=args.dry_run,
                )
            for note in res.get("notes") or []:
                warnings.append(note)
                print(note, file=sys.stderr)
            emit({"schema": 1, "ok": True, "data": res, "warnings": warnings})
            return EXIT_OK

        raise UsageError(f"unknown command {args.cmd}")
    except UsageError as exc:
        emit({"schema": 1, "ok": False, "error": {"code": "usage", "message": str(exc)}})
        return EXIT_USAGE
    except Exception as exc:  # noqa: BLE001 - every failure becomes a JSON envelope
        code = getattr(exc, "code", "error")
        extra = getattr(exc, "extra", {})
        emit({"schema": 1, "ok": False, "error": {"code": code, "message": str(exc), **extra}})
        return EXIT_USAGE if code == "usage" else EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
