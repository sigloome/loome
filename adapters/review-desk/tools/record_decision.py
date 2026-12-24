#!/usr/bin/env python3
"""Record a prototype decision in loome with `stage: prototype`.

Decisions never live in review-desk; this wrapper calls `loome data add decision`
against the project slug in review-desk.json (honoring LOOME_DATA_PY and LOOME_DATA_DB),
always setting `stage: "prototype"` and `scope: "project"`, and prefixing the title
with `[<spec>]` so the review shell displays it under that feature.

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import serve  # noqa: E402

DECISION_TYPES = ("product", "technical")
DECISION_STATUSES = ("proposed", "decided", "rejected")
DECISION_ORIGINS = ("user_override", "user_authored", "ai_recommended")


def add_prototype_decision(
    spec: str,
    title: str,
    decision_type: str = "product",
    *,
    status: str = "proposed",
    question: str | None = None,
    recommendation: str | None = None,
    decision: str | None = None,
    decided_by: str | None = None,
    decision_origin: str | None = None,
    decided_at: str | None = None,
    user_words: str | None = None,
    repos: list[str] | None = None,
    scopes: list[str] | None = None,
    chosen: str | None = None,
    candidates: list[dict] | None = None,
    switchable: str | None = None,
    work_item: str | None = None,
    op_id: str | None = None,
    dry_run: bool = False,
    project: str | None = None,
) -> dict:
    """Write a prototype-stage decision to loome and optionally link it to a work item."""
    if not serve.SPEC_RE.match(spec):
        raise ValueError(f"invalid spec id: {spec!r}")
    if decision_type not in DECISION_TYPES:
        raise ValueError(f"decision_type must be one of {DECISION_TYPES}")
    if status not in DECISION_STATUSES:
        raise ValueError(f"status must be one of {DECISION_STATUSES}")
    if decision_origin is not None and decision_origin not in DECISION_ORIGINS:
        raise ValueError(f"decision_origin must be one of {DECISION_ORIGINS}")

    script = serve.loome_data_py()
    if not script.is_file():
        raise FileNotFoundError(f"loome_data.py not found at {script} (set LOOME_DATA_PY)")
    slug = (project or "").strip() or serve.project_config()["loome_project"]

    prefix = f"[{spec}]"
    clean_title = title.strip()
    if clean_title.startswith(prefix):
        body_title = clean_title[len(prefix):].strip()
    else:
        body_title = clean_title
    if not body_title:
        raise ValueError("title must not be empty")
    clean_title = f"{prefix} {body_title}"

    payload: dict = {
        "type": decision_type,
        "scope": "project",
        "stage": "prototype",
    }
    if question:
        payload["question"] = question
    if recommendation:
        payload["recommendation"] = recommendation
    if decision:
        payload["decision"] = decision
    if decided_by:
        payload["decided_by"] = decided_by
    if decision_origin:
        payload["decision_origin"] = decision_origin
    if decided_at:
        payload["decided_at"] = decided_at
    if user_words:
        payload["user_words"] = user_words
    if repos:
        payload["repos"] = list(repos)
    if scopes:
        payload["scopes"] = list(scopes)
    if chosen:
        payload["chosen"] = chosen
    if candidates is not None:
        payload["candidates"] = candidates
    if switchable:
        payload["switchable"] = switchable

    db = os.environ.get("LOOME_DATA_DB")
    base = [sys.executable, "-B", str(script), *(["--db", db] if db else [])]
    cmd = [
        *base, "add", "decision",
        "--project", slug,
        "--title", clean_title,
        "--status", status,
        "--data", json.dumps(payload, ensure_ascii=False),
    ]
    if op_id:
        cmd += ["--op-id", op_id]
    if dry_run:
        cmd.append("--dry-run")

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, cwd=str(ROOT))
    try:
        out = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"loome data add returned non-JSON (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[:500]}"
        ) from exc
    if proc.returncode != 0 or not isinstance(out, dict) or not out.get("ok"):
        raise RuntimeError(f"loome data add failed: {proc.stderr or out}")

    result = out["data"]
    if work_item and not dry_run:
        rec_id = result["record"]["id"]
        link_cmd = [*base, "link", rec_id, "applies_to", work_item]
        lproc = subprocess.run(link_cmd, capture_output=True, text=True, timeout=20, cwd=str(ROOT))
        try:
            lout = json.loads(lproc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"loome data link returned non-JSON (exit {lproc.returncode}): "
                f"{(lproc.stderr or lproc.stdout).strip()[:500]}"
            ) from exc
        if lproc.returncode != 0 or not isinstance(lout, dict) or not lout.get("ok"):
            raise RuntimeError(f"loome data link failed: {lproc.stderr or lout}")
        result["linked"] = lout["data"]

    with serve._cache_lock:
        serve._cache.clear()
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Write a stage=prototype decision to loome.")
    ap.add_argument("--spec", required=True, help="feature id, e.g. KC-01")
    ap.add_argument("--title", required=True, help="decision title (prefixed with [<spec>] if missing)")
    ap.add_argument("--type", dest="decision_type", choices=DECISION_TYPES, default="product")
    ap.add_argument("--status", choices=DECISION_STATUSES, default="proposed")
    ap.add_argument("--question")
    ap.add_argument("--recommendation")
    ap.add_argument("--decision")
    ap.add_argument("--decided-by")
    ap.add_argument("--origin", choices=DECISION_ORIGINS,
                    help="decision origin: user_override, user_authored or ai_recommended")
    ap.add_argument("--decided-at")
    ap.add_argument("--user-words")
    ap.add_argument("--repo", action="append", help="repo or <repo>:proto/<name> (repeatable)")
    ap.add_argument("--scope-path", action="append", help="<repo>:<path glob> (repeatable)")
    ap.add_argument("--chosen", help="provisional technical solution picked for the prototype")
    ap.add_argument("--candidates", help="JSON list of compared candidates [{name, comparison}, ...]")
    ap.add_argument("--switchable", help="how the prototype keeps switching to another candidate easy")
    ap.add_argument("--work-item", help="work item ref to link applies_to")
    ap.add_argument("--project", help="loome project slug (overrides REVIEW_DESK_PROJECT / review-desk.json)")
    ap.add_argument("--op-id", help="idempotency key")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    try:
        parsed_candidates = json.loads(args.candidates) if args.candidates else None
        result = add_prototype_decision(
            args.spec,
            args.title,
            args.decision_type,
            status=args.status,
            question=args.question,
            recommendation=args.recommendation,
            decision=args.decision,
            decided_by=args.decided_by,
            decision_origin=args.origin,
            decided_at=args.decided_at,
            user_words=args.user_words,
            repos=args.repo,
            scopes=args.scope_path,
            chosen=args.chosen,
            candidates=parsed_candidates,
            switchable=args.switchable,
            work_item=args.work_item,
            op_id=args.op_id,
            dry_run=args.dry_run,
            project=args.project,
        )
    except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "data": result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
