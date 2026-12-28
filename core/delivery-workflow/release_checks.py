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
from pathlib import Path
from typing import Any

import gates

SCHEMA_VERSION = 1
DEFAULT_MANIFEST_NAME = "release-checks.json"
VALID_WHEN = ("pre_release", "post_deploy")
VALID_MODE = ("block", "warn")
VALID_STATUS = ("passed", "failed", "escalated")
COMPLETION_CLOSED_STATES = ("done", "declined", "duplicate", "cancelled", "archived")


class ReleaseCheckError(gates.GateError):
    """Error raised when a release-check manifest or command input is invalid."""

    def __init__(self, message: str, code: str = "invalid", extra: dict | None = None):
        super().__init__(code, message, extra=extra)


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_manifest_path(evidence_path: str | Path | None = None, checks_path: str | Path | None = None) -> Path:
    """Resolve `release-checks.json`: explicit `--checks` wins, else sibling next to `gate-evidence.json`."""
    if checks_path is not None:
        return Path(checks_path).expanduser()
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
    if ver != SCHEMA_VERSION:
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


def _is_work_item_closed(db, ref: str) -> tuple[bool, str | None]:
    """Return `(is_closed, status_or_error)` for an escalated work item."""
    if db is None or not ref:
        return False, None
    try:
        rec = db.get(ref)
    except Exception:  # noqa: BLE001 - treat unreadable/missing escalated item as open (fail-closed)
        return False, "missing"
    if rec.get("kind") != "work_item":
        return False, f"kind:{rec.get('kind')}"
    data = rec.get("data") or {}
    st = data.get("status") or data.get("state") or "intake"
    return st in COMPLETION_CLOSED_STATES, st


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
        `status == "escalated"` with a linked `work_item` in `COMPLETION_CLOSED_STATES`.
      - `mode == "warn"`: missing or non-passed emits `WARN` without blocking.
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
            closed, wi_st = _is_work_item_closed(db, wi_ref) if wi_ref else (False, None)
            if mode == "block":
                if phase == "completed" and wi_ref and closed:
                    continue
                detail = f"escalated to {wi_ref} ({wi_st or 'open'})" if wi_ref else "escalated without work_item"
                blocks.append(f"{cid}{title} [{chk['when']}/{mode}]: {detail}")
            else:
                detail = f"escalated to {wi_ref} ({wi_st or 'open'})" if wi_ref else "escalated"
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

    Links `derived_from` -> target work item. If check `mode == "block"`, also links `blocks_completion`
    -> target work item so `completed` remains blocked until the escalated work item is closed.
    """
    reason_clean = (reason or "").strip()
    if not reason_clean:
        raise ReleaseCheckError("escalating a release check requires non-empty --reason", "usage")
    mpath = resolve_manifest_path(evidence_path, checks_path)
    manifest = load_manifest(mpath, required=True)
    known = {c["id"]: c for c in manifest.get("checks") or []}
    if check_id not in known:
        raise ReleaseCheckError(f"unknown check id {check_id!r} in {mpath}", "not_found")
    chk = known[check_id]
    target = db.get(work_item_ref)
    if target.get("kind") != "work_item":
        raise ReleaseCheckError(f"{work_item_ref!r} is a {target.get('kind')}, not a work_item", "usage")

    data = gates.read_evidence(evidence_path)
    ev = data.setdefault("evidence", {})
    if not isinstance(ev, dict):
        raise ReleaseCheckError(f"evidence {evidence_path}: 'evidence' must be a JSON object", "invalid")
    rc = ev.setdefault("release_checks", {})
    if not isinstance(rc, dict):
        raise ReleaseCheckError(f"evidence {evidence_path}: 'evidence.release_checks' must be a JSON object", "invalid")

    import argparse
    import data as data_mod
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
    add_ns = argparse.Namespace(
        source="manual",
        ref=f"release-check:{target['id']}:{check_id}",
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
        blocks_release=[],
        warns_release=[],
        blocks_completion=[target["id"]] if chk["mode"] == "block" else [],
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
        "blocks_completion": chk["mode"] == "block",
        "work_item": created,
        "outcome": entry,
    }
