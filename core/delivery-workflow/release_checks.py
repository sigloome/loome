"""Declarative release checks (`release-checks.json`) integrated with `gate-evidence.json`.

Schema v1 (`release-checks.json`):
{
  "schema_version": 1,
  "requirement_id": "<optional>",
  "checks": [
    {
      "id": "RC-1",
      "when": "pre_release" | "post_deploy",
      "mode": "block" | "warn",
      "verify": "<read-only command, query, or verification instruction>",
      "fallback": "<optional rollback / escalation guidance>",
      "title": "<optional short label>"
    }
  ]
}

Execution outcomes live in `gate-evidence.json` under `evidence.release_checks`:
{
  "<check_id>": {
    "status": "passed" | "failed" | "escalated",
    "evidence": "<proof or escalation summary>",
    "checked_at": "<ISO UTC timestamp>",
    "checked_by": "<actor>",
    "work_item": "<WI ref when status == 'escalated'>"
  }
}

Python standard library only.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from pathlib import Path
from typing import Any

import data as data_mod
import gates

SCHEMA_VERSION = 1
DEFAULT_MANIFEST_NAME = "release-checks.json"
VALID_WHEN = ("pre_release", "post_deploy")
VALID_MODE = ("block", "warn")
VALID_STATUS = ("passed", "failed", "escalated")


class ReleaseCheckError(gates.GateError):
    """Error raised when a release-check manifest or command input is invalid."""

    def __init__(self, message: str, code: str = "invalid", extra: dict | None = None):
        super().__init__(code, message, extra=extra)


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_manifest_path(evidence_path: str | Path | None = None, checks_path: str | Path | None = None) -> Path:
    """Resolve `release-checks.json`: explicit `--checks` wins, else sibling next to `gate-evidence.json`."""
    if checks_path is not None:
        raw = str(checks_path).strip()
        if not raw:
            raise ReleaseCheckError("--checks path must be non-empty", "usage")
        return Path(raw).expanduser()
    if evidence_path is None:
        raise ReleaseCheckError("either --checks or --evidence is required to locate release-checks.json", "usage")
    return Path(evidence_path).expanduser().resolve().parent / DEFAULT_MANIFEST_NAME


def validate_check_entry(entry: Any) -> dict[str, Any]:
    """Validate and normalize one check declaration."""
    if not isinstance(entry, dict):
        raise ReleaseCheckError("each release check must be a JSON object", "invalid")
    cid = entry.get("id")
    if not isinstance(cid, str) or not cid.strip():
        raise ReleaseCheckError("release check 'id' must be a non-empty string", "invalid")
    cid = cid.strip()
    when = entry.get("when")
    if when not in VALID_WHEN:
        raise ReleaseCheckError(
            f"release check {cid!r}: 'when' must be one of {', '.join(VALID_WHEN)} (got {when!r})",
            "invalid",
        )
    mode = entry.get("mode")
    if mode not in VALID_MODE:
        raise ReleaseCheckError(
            f"release check {cid!r}: 'mode' must be one of {', '.join(VALID_MODE)} (got {mode!r})",
            "invalid",
        )
    verify = entry.get("verify")
    if not isinstance(verify, str) or not verify.strip():
        raise ReleaseCheckError(f"release check {cid!r}: 'verify' must be a non-empty string", "invalid")
    fallback = entry.get("fallback", "")
    if fallback is None:
        fallback = ""
    if not isinstance(fallback, str):
        raise ReleaseCheckError(f"release check {cid!r}: 'fallback' must be a string", "invalid")
    out: dict[str, Any] = {
        "id": cid,
        "when": when,
        "mode": mode,
        "verify": verify.strip(),
        "fallback": fallback.strip(),
    }
    title = entry.get("title")
    if title is not None:
        if not isinstance(title, str):
            raise ReleaseCheckError(f"release check {cid!r}: 'title' must be a string", "invalid")
        if title.strip():
            out["title"] = title.strip()
    return out


def validate_manifest(data: Any, path: Path | None = None) -> dict[str, Any]:
    """Validate a `release-checks.json` document."""
    where = f" ({path})" if path else ""
    if not isinstance(data, dict):
        raise ReleaseCheckError(f"release checks manifest{where} must be a JSON object", "invalid")
    ver = data.get("schema_version")
    if ver != SCHEMA_VERSION or isinstance(ver, bool):
        raise ReleaseCheckError(
            f"release checks manifest{where}: schema_version must be {SCHEMA_VERSION} (got {ver!r})",
            "invalid",
        )
    raw_checks = data.get("checks")
    if not isinstance(raw_checks, list):
        raise ReleaseCheckError(f"release checks manifest{where}: 'checks' must be a list", "invalid")
    seen_ids: set[str] = set()
    checks: list[dict[str, Any]] = []
    for raw in raw_checks:
        entry = validate_check_entry(raw)
        if entry["id"] in seen_ids:
            raise ReleaseCheckError(f"release checks manifest{where}: duplicate check id {entry['id']!r}", "invalid")
        seen_ids.add(entry["id"])
        checks.append(entry)
    out: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "checks": checks}
    req_id = data.get("requirement_id")
    if isinstance(req_id, str) and req_id.strip():
        out["requirement_id"] = req_id.strip()
    return out


def load_manifest(path: str | Path, *, required: bool = False) -> dict[str, Any] | None:
    """Load and validate `release-checks.json`. Returns None if absent and not required."""
    p = Path(path)
    if not p.exists():
        if required:
            raise ReleaseCheckError(f"release checks manifest not found: {p}", "not_found")
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ReleaseCheckError(f"cannot read release checks manifest {p}: {exc}", "invalid") from exc
    except ValueError as exc:
        raise ReleaseCheckError(f"release checks manifest {p} is not valid JSON: {exc}", "invalid") from exc
    return validate_manifest(raw, p)


def save_manifest(path: str | Path, manifest: dict[str, Any]) -> Path:
    """Validate and write `release-checks.json`."""
    p = Path(path)
    normalized = validate_manifest(manifest, p)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(normalized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def _write_evidence(evidence_path: str | Path, data: dict[str, Any]) -> None:
    p = Path(evidence_path)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _outcomes_from_evidence(evidence_data: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(evidence_data, dict):
        return {}
    ev = evidence_data.get("evidence")
    if not isinstance(ev, dict):
        return {}
    rc = ev.get("release_checks")
    if not isinstance(rc, dict):
        return {}
    return {k: v for k, v in rc.items() if isinstance(k, str) and isinstance(v, dict)}


def _is_work_item_closed(db, ref: str, *, allow_released: bool = False) -> tuple[bool, str | None]:
    """Return `(is_closed, status_or_error)` for an escalated work item."""
    clean_ref = gates.valid_work_item_ref(ref)
    if clean_ref is None:
        return False, "invalid_ref"
    if db is None:
        return False, None
    try:
        rec = db.get(clean_ref)
    except data_mod.DataError as exc:
        return False, exc.code
    if rec.get("kind") != "work_item":
        return False, f"kind:{rec.get('kind')}"
    import work_items as work_items_mod  # noqa: PLC0415
    data = rec.get("data") or {}
    st = data.get("status") or data.get("state") or "intake"
    closed_states = (
        work_items_mod.CLOSED_PRE_RELEASE_STATES
        if allow_released
        else work_items_mod.COMPLETION_CLOSED_STATES
    )
    return st in closed_states, st


def evaluate_checks(
    phase: str,
    manifest: dict[str, Any] | None,
    evidence_data: dict[str, Any] | None,
    *,
    db=None,
) -> tuple[list[str], list[str]]:
    """Evaluate declared release checks for `phase`.

    Returns `(block_reasons, warn_lines)`.
    - `released`: checks with `when == "pre_release"`. `post_deploy` checks never block `released`.
    - `completed`: checks with `when in ("pre_release", "post_deploy")`.
      - `mode == "block"`: passes if `status == "passed"` with non-empty `evidence`, or
        `status == "escalated"` with a linked `work_item` closed (`CLOSED_PRE_RELEASE_STATES`
        including `released` for `when == "pre_release"`; `COMPLETION_CLOSED_STATES` excluding
        `released` for `when == "post_deploy"`).
      - `mode == "warn"`: missing or non-passed emits `WARN` without blocking (a closed escalated
        `work_item` clears the warning).
    """
    if not manifest or phase not in ("released", "completed"):
        return [], []
    applicable_when = ("pre_release",) if phase == "released" else ("pre_release", "post_deploy")
    outcomes = _outcomes_from_evidence(evidence_data)
    blocks: list[str] = []
    warns: list[str] = []

    for chk in manifest.get("checks") or []:
        if chk.get("when") not in applicable_when:
            continue
        cid = chk["id"]
        mode = chk["mode"]
        title = f" ({chk['title']})" if chk.get("title") else ""
        outcome = outcomes.get(cid)
        status = outcome.get("status") if outcome else None
        proof = str(outcome.get("evidence") or "").strip() if outcome else ""

        if status == "passed" and proof:
            continue

        if status == "escalated":
            wi_ref = outcome.get("work_item") if outcome else None
            is_pre = chk.get("when") == "pre_release"
            closed, wi_st = _is_work_item_closed(db, wi_ref, allow_released=is_pre) if wi_ref is not None else (False, None)
            if wi_ref is not None and closed:
                continue
            if mode == "block":
                detail = f"escalated to {wi_ref} ({wi_st or 'open'})" if wi_ref is not None else "escalated without work_item"
                blocks.append(f"{cid}{title} [{chk['when']}/{mode}]: {detail}")
            else:
                detail = f"escalated to {wi_ref} ({wi_st or 'open'})" if wi_ref is not None else "escalated"
                warns.append(f"WARN release-check {cid}{title} [{chk['when']}/{mode}]: {detail}")
            continue

        if status == "passed" and not proof:
            reason = "status is passed but evidence is empty"
        elif status == "failed":
            reason = f"failed ({proof})" if proof else "failed"
        elif status is None:
            reason = "not recorded"
        else:
            reason = f"invalid status {status!r}"

        if mode == "block":
            blocks.append(f"{cid}{title} [{chk['when']}/{mode}]: {reason}")
        else:
            warns.append(f"WARN release-check {cid}{title} [{chk['when']}/{mode}]: {reason}")

    return blocks, warns


def add_check(
    manifest_path: str | Path,
    *,
    check_id: str,
    when: str,
    mode: str,
    verify: str,
    fallback: str = "",
    title: str | None = None,
    requirement_id: str | None = None,
) -> dict[str, Any]:
    """Add or update a check declaration in `release-checks.json`."""
    p = Path(manifest_path)
    manifest = load_manifest(p, required=False) or {"schema_version": SCHEMA_VERSION, "checks": []}
    if requirement_id and not manifest.get("requirement_id"):
        manifest["requirement_id"] = requirement_id
    entry = validate_check_entry({
        "id": check_id,
        "when": when,
        "mode": mode,
        "verify": verify,
        "fallback": fallback,
        **({"title": title} if title else {}),
    })
    checks = list(manifest.get("checks") or [])
    replaced = False
    for idx, existing in enumerate(checks):
        if existing.get("id") == entry["id"]:
            checks[idx] = entry
            replaced = True
            break
    if not replaced:
        checks.append(entry)
    manifest["checks"] = checks
    save_manifest(p, manifest)
    return {"path": str(p), "check": entry, "replaced": replaced, "total": len(checks)}


def list_checks(
    manifest_path: str | Path,
    evidence_path: str | Path | None = None,
) -> dict[str, Any]:
    """List declared checks joined with their recorded outcomes from `gate-evidence.json`."""
    p = Path(manifest_path)
    manifest = load_manifest(p, required=False)
    if manifest is None:
        return {"path": str(p), "exists": False, "checks": [], "summary": {"total": 0, "passed": 0, "failed": 0, "escalated": 0, "pending": 0}}
    evidence_data = gates.read_evidence(evidence_path) if evidence_path and Path(evidence_path).exists() else None
    outcomes = _outcomes_from_evidence(evidence_data)
    rows = []
    counts = {"total": 0, "passed": 0, "failed": 0, "escalated": 0, "pending": 0}
    for chk in manifest.get("checks") or []:
        cid = chk["id"]
        outcome = outcomes.get(cid)
        st = outcome.get("status") if outcome else None
        counts["total"] += 1
        if st in ("passed", "failed", "escalated"):
            counts[st] += 1
        else:
            counts["pending"] += 1
        rows.append({**chk, "outcome": outcome})
    return {
        "path": str(p),
        "exists": True,
        "schema_version": manifest["schema_version"],
        **({"requirement_id": manifest["requirement_id"]} if manifest.get("requirement_id") else {}),
        "checks": rows,
        "summary": counts,
    }


def record_check(
    evidence_path: str | Path,
    *,
    check_id: str,
    status: str,
    proof: str,
    by: str = "agent",
    checks_path: str | Path | None = None,
) -> dict[str, Any]:
    """Record a `passed` or `failed` outcome in `gate-evidence.json` under `evidence.release_checks`."""
    if status not in ("passed", "failed"):
        raise ReleaseCheckError("record status must be 'passed' or 'failed' (use 'escalate' for escalations)", "usage")
    proof_clean = (proof or "").strip()
    if not proof_clean:
        raise ReleaseCheckError("recording a release check requires non-empty --proof", "usage")
    mpath = resolve_manifest_path(evidence_path, checks_path)
    manifest = load_manifest(mpath, required=True)
    known = {c["id"]: c for c in manifest.get("checks") or []}
    if check_id not in known:
        raise ReleaseCheckError(f"unknown check id {check_id!r} in {mpath}", "not_found")
    data = gates.read_evidence(evidence_path)
    ev = data.setdefault("evidence", {})
    if not isinstance(ev, dict):
        raise ReleaseCheckError(f"evidence {evidence_path}: 'evidence' must be a JSON object", "invalid")
    rc = ev.setdefault("release_checks", {})
    if not isinstance(rc, dict):
        raise ReleaseCheckError(f"evidence {evidence_path}: 'evidence.release_checks' must be a JSON object", "invalid")
    entry = {
        "status": status,
        "evidence": proof_clean,
        "checked_at": _now_iso(),
        "checked_by": by,
    }
    rc[check_id] = entry
    _write_evidence(evidence_path, data)
    return {"evidence": str(evidence_path), "id": check_id, "outcome": entry, "check": known[check_id]}


def escalate_check(
    db,
    evidence_path: str | Path,
    *,
    check_id: str,
    work_item_ref: str,
    reason: str,
    by: str = "agent",
    checks_path: str | Path | None = None,
    title: str | None = None,
    priority: str | None = None,
    rules=None,
    project: str | None = None,
    delivery_cfg: dict | None = None,
) -> dict[str, Any]:
    """Escalate a release check into an independent work item and record `status: escalated`.

    Links `derived_from` -> target work item. If check `mode == "block"`, links `blocks_release`
    for `when == "pre_release"` checks or `blocks_completion` for `when == "post_deploy"` checks.
    """
    reason_clean = (reason or "").strip()
    if not reason_clean:
        raise ReleaseCheckError("escalating a release check requires non-empty --reason", "usage")
    clean_target_ref = gates.valid_work_item_ref(work_item_ref)
    if clean_target_ref is None:
        raise ReleaseCheckError(f"invalid work_item reference: {work_item_ref!r}", "usage")
    mpath = resolve_manifest_path(evidence_path, checks_path)
    manifest = load_manifest(mpath, required=True)
    known = {c["id"]: c for c in manifest.get("checks") or []}
    if check_id not in known:
        raise ReleaseCheckError(f"unknown check id {check_id!r} in {mpath}", "not_found")
    chk = known[check_id]
    target = db.get(clean_target_ref)
    if target.get("kind") != "work_item":
        raise ReleaseCheckError(f"{clean_target_ref!r} is a {target.get('kind')}, not a work_item", "usage")

    data = gates.read_evidence(evidence_path)
    ev = data.setdefault("evidence", {})
    if not isinstance(ev, dict):
        raise ReleaseCheckError(f"evidence {evidence_path}: 'evidence' must be a JSON object", "invalid")
    rc = ev.setdefault("release_checks", {})
    if not isinstance(rc, dict):
        raise ReleaseCheckError(f"evidence {evidence_path}: 'evidence.release_checks' must be a JSON object", "invalid")

    import argparse
    import work_items as work_items_mod

    wi_title = (title or "").strip() or f"Follow-up release check {check_id}: {chk.get('title') or chk['verify'][:60]}"
    target_label = data_mod.label(target)
    summary_parts = [
        f"Escalated from release check {check_id} ({chk['when']}/{chk['mode']}) on {target_label}.",
        f"Reason: {reason_clean}",
        f"Verify: {chk['verify']}",
    ]
    if chk.get("fallback"):
        summary_parts.append(f"Fallback: {chk['fallback']}")

    wi_svc = work_items_mod.WorkItems(db, project, rules, delivery_cfg=delivery_cfg)
    base_ref = f"release-check:{target['id']}:{check_id}"
    allow_released = chk["when"] == "pre_release"
    closed_set = (
        work_items_mod.CLOSED_PRE_RELEASE_STATES
        if allow_released
        else work_items_mod.COMPLETION_CLOSED_STATES
    )
    esc_ref = base_ref
    # Reuse the currently escalated open work item if one exists; otherwise if base_ref
    # points to a closed work item, allocate a fresh unique ref so re-escalation opens a new item.
    prev_outcome = rc.get(check_id) if isinstance(rc.get(check_id), dict) else None
    prev_ref = gates.valid_work_item_ref(prev_outcome.get("work_item")) if prev_outcome else None
    reused_open = False
    if prev_ref is not None:
        try:
            prev_rec = db.get(prev_ref)
        except data_mod.DataError:
            prev_rec = None
        if prev_rec and prev_rec.get("kind") == "work_item":
            prev_data = prev_rec.get("data") or {}
            prev_st = prev_data.get("status") or prev_data.get("state") or "intake"
            if prev_st not in closed_set and isinstance(prev_data.get("ref"), str) and prev_data["ref"]:
                esc_ref = prev_data["ref"]
                reused_open = True
            elif prev_st in closed_set:
                esc_ref = f"{base_ref}:{uuid.uuid4().hex[:8]}"
    if not reused_open and esc_ref == base_ref:
        for existing in wi_svc.all():
            if existing.get("source") == "manual" and existing.get("ref") == base_ref:
                if existing.get("status") in closed_set:
                    esc_ref = f"{base_ref}:{uuid.uuid4().hex[:8]}"
                break

    link_rel = None
    if chk["mode"] == "block":
        link_rel = "blocks_release" if chk["when"] == "pre_release" else "blocks_completion"

    add_ns = argparse.Namespace(
        source="manual",
        ref=esc_ref,
        title=wi_title,
        summary="\n".join(summary_parts),
        requester=by,
        assignee=None,
        type="chore",
        kind=None,
        parent=None,
        visibility="private",
        status="intake",
        repo=[],
        priority=priority or ("P1" if chk["mode"] == "block" else "P2"),
        link=[],
        attachment=[],
        received_at=None,
        due=None,
        trigger=None,
        derived_from=[target["id"]],
        depends_on=[],
        blocks_release=[target["id"]] if link_rel == "blocks_release" else [],
        warns_release=[],
        blocks_completion=[target["id"]] if link_rel == "blocks_completion" else [],
        pre_release=[],
        pre_release_mode=None,
        subject_version=None,
        bucket="work",
        channel_origin=None,
        callback=[],
        input_id=None,
        unblock_delay=None,
        by=by,
    )
    created = wi_svc.add(add_ns)
    wi_label = data_mod.label(created)
    # Ensure required blocking link exists even when deduplicating onto an existing open work item.
    if link_rel is not None:
        db.link(created["id"], link_rel, target["id"])

    entry = {
        "status": "escalated",
        "evidence": reason_clean,
        "checked_at": _now_iso(),
        "checked_by": by,
        "work_item": wi_label,
    }
    rc[check_id] = entry
    _write_evidence(evidence_path, data)
    return {
        "evidence": str(evidence_path),
        "id": check_id,
        "mode": chk["mode"],
        "blocks_release": link_rel == "blocks_release",
        "blocks_completion": link_rel == "blocks_completion",
        "work_item": created,
        "outcome": entry,
    }
