"""Unified failure-triage state machine for stop stalls and work-item failures (D-2a6564cb, D-53ea2c52).

Standard library only; zero host/tool names; zero natural-language regex/keyword wordlists.
Stores private JSON records under `<state-root>/data/stops/failures/<safe_failure_key>.json`
(directory 0700, files 0600, atomic O_NOFOLLOW writes bounded under `<state-root>`, G1-redacted).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

from . import stops

FAILURES_DIR = "failures"
STATES = ("pending", "diagnosing", "replanning", "split", "escalated_hitl", "resolved")
ACTIVE_STATES = ("pending", "diagnosing", "replanning")
SOURCES = (
    "stop_stall",
    "run_failed",
    "run_manual",
    "prep_failed",
    "repro_failed",
    "repro_not_reproduced",
    "self_apply_failed",
    "launch_failed",
    "tick_error",
)
ACTIONS = ("replan", "split", "hitl")
REPRO_NOT_REPRODUCED_ACTIONS = ("confirm_cannot_reproduce", "replan", "hitl")
CONFIDENCE_LEVELS = ("high", "medium", "low")
HITL_GATES = ("decision", "credentials", "permission", "decision_conflict", "other")
HARD_GATE_ERROR_CODES = frozenset({
    "save_failed",
    "safety_path_requires_human",
    "unverifiable_liveness",
    "unverifiable",
    "run_store",
    "denied",
})
TRANSIENT_INTERNAL_ERROR_CODES = frozenset({
    "start_usage",
    "no_result",
})
_RAW_RECORD_ID_RE = re.compile(r"^[a-z]{2,4}-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MAX_REPLANS_CEILING = 3
MAX_DIAGNOSE_ATTEMPTS_CEILING = 2
MAX_SUBTASKS = 5
_SAFE_SUBTASK_TYPES = ("task", "bug", "chore", "improvement", "feature")


def failures_dir(sr: Path | str) -> Path:
    return stops._work_dir(sr) / FAILURES_DIR


def safe_failure_key(key: str) -> str:
    return stops.safe_checkpoint_ref(key)


def failure_path(sr: Path | str, key: str) -> Path:
    return failures_dir(sr) / f"{safe_failure_key(key)}.json"


def build_failure_key(source: str, primary_id: Any, episode: Any = "", code: Any = "") -> str:
    """Deterministic, collision-resistant key per failure episode so ticks never spam duplicates."""
    if source not in SOURCES:
        raise stops.StopsError(f"unknown failure_triage source {source!r}", "usage")
    payload = json.dumps(
        [source, str(primary_id or ""), str(episode or ""), str(code or "")],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return "ft-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def _redact(value: Any, limit: int = 1000) -> str:
    if value is None:
        return ""
    return stops._redact_text(value, limit=limit)


def _redact_trace(items: Any) -> list[str]:
    out: list[str] = []
    for x in items or ():
        s = _redact(x, limit=400).strip()
        if s and s not in out[-1:]:
            out.append(s)
    return out[-20:]


def _redact_meta_value(val: Any) -> Any:
    if isinstance(val, str):
        return _redact(val, limit=600)
    if isinstance(val, list):
        return [_redact_meta_value(v) for v in val[:20]]
    if isinstance(val, dict):
        return {str(k): _redact_meta_value(v) for k, v in val.items()}
    return val


def _sanitize_meta(meta: Any) -> dict[str, Any]:
    if not isinstance(meta, dict):
        return {}
    preserve_keys = frozenset({
        "basis", "post_merge_sha", "applied_sha", "rollback_ref", "ref",
        "branch", "pool", "commit", "run_id", "outcome", "code",
    })
    out: dict[str, Any] = {}
    for k, v in meta.items():
        ks = str(k)
        if ks in preserve_keys and (isinstance(v, str) or v is None):
            out[ks] = v
        elif ks == "repro_result" and isinstance(v, dict):
            rr = dict(v)
            for txt_k in ("evidence", "environment", "needs"):
                if isinstance(rr.get(txt_k), str):
                    rr[txt_k] = _redact(rr[txt_k], limit=1000)
            out[ks] = rr
        elif ks == "split_children" and isinstance(v, list):
            out[ks] = v[:MAX_SUBTASKS]
        else:
            out[ks] = _redact_meta_value(v)
    return out


def _sanitize_diagnosis_dict(diag: Any) -> dict[str, Any] | None:
    if not isinstance(diag, dict):
        return None
    base = stops._redact_diagnosis(diag)
    if not isinstance(base, dict):
        return None
    if isinstance(diag.get("subtasks"), list):
        clean_subs = []
        for st in diag["subtasks"][:MAX_SUBTASKS]:
            if not isinstance(st, dict):
                continue
            title = _redact(st.get("title") or "", limit=240).strip()
            if not title:
                continue
            stype = st.get("type") if st.get("type") in _SAFE_SUBTASK_TYPES else "task"
            acc = [_redact(a, limit=300).strip() for a in (st.get("acceptance") or []) if str(a).strip()][:10]
            repos = [str(r).strip() for r in (st.get("repos") or []) if isinstance(r, str) and r.strip()][:10]
            clean_subs.append({
                "title": title,
                "type": stype,
                "acceptance": acc,
                "repos": repos,
                "depends_on_prev": bool(st.get("depends_on_prev", False)),
            })
        base["subtasks"] = clean_subs
    return base


def load_failure(sr: Path | str, failure_key: str, *, fail_open: bool = False) -> dict[str, Any] | None:
    if not isinstance(failure_key, str) or not failure_key.strip():
        return None
    path = failure_path(sr, failure_key.strip())
    data = stops._read_private_json(path, {}, stop_at=Path(sr), fail_open=fail_open)
    if not isinstance(data, dict) or not data:
        return None
    return data


def list_failures(
    sr: Path | str,
    *,
    states: tuple[str, ...] | set[str] | None = None,
    work_item: str | None = None,
    include_resolved: bool = False,
) -> list[dict[str, Any]]:
    fdir = failures_dir(sr)
    if not fdir.exists():
        return []
    stops._reject_symlink_chain(fdir, stop_at=Path(sr))
    allowed = (
        set(states) if states is not None
        else (set(STATES) if include_resolved else set(STATES) - {"resolved"})
    )
    rows: list[dict[str, Any]] = []
    for p in sorted(fdir.iterdir()):
        if p.name.startswith(".") or p.suffix != ".json" or p.is_symlink() or not p.is_file():
            continue
        rec = stops._read_private_json(p, {}, stop_at=Path(sr), fail_open=True)
        if not isinstance(rec, dict) or not rec.get("failure_key"):
            continue
        if rec.get("state") not in allowed:
            continue
        if work_item and rec.get("work_item") != work_item and rec.get("checkpoint_ref") != work_item:
            continue
        rows.append(rec)
    rows.sort(key=lambda r: (str(r.get("updated_at") or ""), str(r.get("failure_key") or "")), reverse=True)
    return rows


def _cumulative_replan_count_locked(
    sr: Path,
    *,
    work_item: str | None = None,
    run_id: str | None = None,
    checkpoint_ref: str | None = None,
) -> int:
    """Highest `replan_count` recorded across all triage episodes or checkpoints for this target."""
    best = 0
    fdir = failures_dir(sr)
    if fdir.exists():
        stops._reject_symlink_chain(fdir, stop_at=sr)
        for p in sorted(fdir.iterdir()):
            if p.name.startswith(".") or p.suffix != ".json" or p.is_symlink() or not p.is_file():
                continue
            other = stops._read_private_json(p, {}, stop_at=sr, fail_open=True)
            if not isinstance(other, dict):
                continue
            same_target = (
                (run_id and other.get("run_id") == run_id)
                or (checkpoint_ref and other.get("checkpoint_ref") == checkpoint_ref)
                or (work_item and other.get("work_item") == work_item)
            )
            if same_target:
                best = max(best, int(other.get("replan_count") or 0))
    cp_target = checkpoint_ref or work_item
    if cp_target:
        cp = stops.read_checkpoint(sr, cp_target, fail_open=True)
        if isinstance(cp, dict):
            best = max(best, int(cp.get("replan_count") or 0))
    return best


def upsert_failure(
    sr: Path | str,
    *,
    failure_key: str | None = None,
    source: str,
    primary_id: Any = "",
    episode: Any = "",
    code: Any = "",
    work_item: str | None = None,
    run_id: str | None = None,
    checkpoint_ref: str | None = None,
    error_code: str | None = None,
    error_detail: str | None = None,
    failure_trace: list[str] | None = None,
    max_replans: int = 2,
    max_diagnose_attempts: int = 1,
    meta: dict[str, Any] | None = None,
    reopen_replanning: bool = False,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Create or idempotently update a `failure_triage` record under lock."""
    if source not in SOURCES:
        raise stops.StopsError(f"unknown failure_triage source {source!r}", "usage")
    key = failure_key or build_failure_key(source, primary_id, episode=episode, code=code)
    sr_path = Path(sr)
    ts = stops.now_iso(now)
    eff_max_replans = min(MAX_REPLANS_CEILING, max(0, int(max_replans)))
    eff_max_diag = min(MAX_DIAGNOSE_ATTEMPTS_CEILING, max(1, int(max_diagnose_attempts)))
    with stops._Lock(sr):
        path = failure_path(sr, key)
        existing = stops._read_private_json(path, {}, stop_at=sr_path, fail_open=False)
        existing = existing if isinstance(existing, dict) else {}
        trace = list(existing.get("failure_trace") or [])
        for line in _redact_trace(failure_trace):
            if line not in trace:
                trace.append(line)
        trace = trace[-20:]
        merged_meta = dict(existing.get("meta") or {})
        if meta:
            merged_meta.update(_sanitize_meta(meta))
        if existing:
            cur_state = existing.get("state") if existing.get("state") in STATES else "pending"
            diag_attempts = int(existing.get("diagnose_attempts") or 0)
            wait_ticks = int(existing.get("wait_ticks") or 0)
            diag_run_id = existing.get("diagnose_run_id")
            if reopen_replanning and cur_state == "replanning":
                cur_state = "pending"
                diag_attempts = 0
                wait_ticks = 0
                diag_run_id = None
                if "failure recurred while replanning" not in trace:
                    trace.append("failure recurred while replanning")
                    trace = trace[-20:]
            replan_count = int(existing.get("replan_count") or 0)
        else:
            cur_state = "pending"
            diag_attempts = 0
            wait_ticks = 0
            diag_run_id = None
            replan_count = _cumulative_replan_count_locked(
                sr_path, work_item=work_item, run_id=run_id, checkpoint_ref=checkpoint_ref,
            )
        rec: dict[str, Any] = {
            "schema": 1,
            "failure_key": key,
            "source": existing.get("source") or source,
            "work_item": work_item if work_item is not None else existing.get("work_item"),
            "run_id": run_id if run_id is not None else existing.get("run_id"),
            "checkpoint_ref": checkpoint_ref if checkpoint_ref is not None else existing.get("checkpoint_ref"),
            "state": cur_state,
            "error_code": error_code if error_code is not None else existing.get("error_code"),
            "error_detail": (
                _redact(error_detail, limit=1000) if error_detail is not None
                else existing.get("error_detail")
            ),
            "failure_trace": trace,
            "replan_count": replan_count,
            "max_replans": int(existing.get("max_replans", eff_max_replans)),
            "diagnose_attempts": diag_attempts,
            "max_diagnose_attempts": int(existing.get("max_diagnose_attempts", eff_max_diag)),
            "wait_ticks": wait_ticks,
            "diagnose_run_id": diag_run_id,
            "diagnosis": existing.get("diagnosis"),
            "hitl_id": existing.get("hitl_id"),
            "meta": merged_meta,
            "created_at": existing.get("created_at") or ts,
            "updated_at": ts,
        }
        stops._ensure_safe_dir(failures_dir(sr), stop_at=sr_path)
        stops._write_private(path, json.dumps(rec, ensure_ascii=False, indent=2) + "\n", stop_at=sr_path)
        return rec


def update_failure(
    sr: Path | str,
    failure_key: str,
    *,
    now: dt.datetime | None = None,
    **changes: Any,
) -> dict[str, Any]:
    """Update specific fields of an existing `failure_triage` record under lock."""
    sr_path = Path(sr)
    with stops._Lock(sr):
        path = failure_path(sr, failure_key)
        existing = stops._read_private_json(path, {}, stop_at=sr_path, fail_open=False)
        if not isinstance(existing, dict) or not existing:
            raise stops.StopsError(f"failure_triage record {failure_key!r} not found", "invalid")
        rec = dict(existing)
        if "state" in changes:
            if changes["state"] not in STATES:
                raise stops.StopsError(f"invalid failure_triage state {changes['state']!r}", "usage")
            rec["state"] = changes["state"]
        for key in ("work_item", "run_id", "checkpoint_ref", "error_code", "diagnose_run_id", "hitl_id"):
            if key in changes:
                rec[key] = changes[key]
        for key in ("replan_count", "max_replans", "diagnose_attempts", "max_diagnose_attempts", "wait_ticks"):
            if key in changes and changes[key] is not None:
                rec[key] = int(changes[key])
        if "error_detail" in changes:
            rec["error_detail"] = _redact(changes["error_detail"], limit=1000) if changes["error_detail"] else None
        if "failure_trace" in changes:
            rec["failure_trace"] = _redact_trace(changes["failure_trace"])
        if "append_trace" in changes and changes["append_trace"]:
            trace = list(rec.get("failure_trace") or [])
            for line in _redact_trace(changes["append_trace"]):
                if line not in trace:
                    trace.append(line)
            rec["failure_trace"] = trace[-20:]
        if "diagnosis" in changes:
            rec["diagnosis"] = _sanitize_diagnosis_dict(changes["diagnosis"])
        if "meta" in changes and isinstance(changes["meta"], dict):
            rec["meta"] = _sanitize_meta(changes["meta"])
        rec["updated_at"] = stops.now_iso(now)
        stops._ensure_safe_dir(failures_dir(sr), stop_at=sr_path)
        stops._write_private(path, json.dumps(rec, ensure_ascii=False, indent=2) + "\n", stop_at=sr_path)
        return rec


def build_diagnose_prompt(
    record: dict[str, Any],
    *,
    checkpoint: dict[str, Any] | None = None,
    work_item_data: dict[str, Any] | None = None,
) -> str:
    """Build a read-only diagnostic prompt for `record` (zero host/tool names, G1-redacted)."""
    source = record.get("source") or "run_failed"
    lines = [
        "Diagnose this work-item failure or stall using read-only inspection only.",
        "Do NOT modify or create any files, do NOT run destructive commands, and do NOT weaken acceptance criteria.",
        "",
        f"Failure key: {record.get('failure_key')}",
        f"Source: {source}",
        f"Work item: {record.get('work_item') or '-'}",
        f"Run ID: {record.get('run_id') or '-'}",
        f"Error code: {record.get('error_code') or '-'}",
        f"Replan count: {record.get('replan_count', 0)} / {record.get('max_replans', 2)}",
    ]
    if record.get("error_detail"):
        lines.append(f"Error detail: {_redact(record['error_detail'], limit=800)}")
    trace = record.get("failure_trace") or []
    if trace:
        lines.append("Failure trace:")
        lines.extend(f"- {_redact(t, limit=300)}" for t in trace[-10:])
    if isinstance(checkpoint, dict) and checkpoint:
        lines.extend([
            "",
            "Checkpoint snapshot:",
            f"- state: {checkpoint.get('state')}, stall_reason: {checkpoint.get('stall_reason') or '-'}",
            f"- summary: {_redact(checkpoint.get('summary') or '', limit=500)}",
        ])
        if checkpoint.get("remaining"):
            lines.append("- remaining:")
            for r in checkpoint["remaining"][:8]:
                if isinstance(r, dict):
                    lines.append(f"  - {r.get('id', '?')}: {_redact(r.get('action') or '', limit=200)}")
        if isinstance(checkpoint.get("git"), dict):
            g = checkpoint["git"]
            lines.append(f"- git branch={g.get('branch') or '-'}, dirty={g.get('dirty_files') or []}")
    if isinstance(work_item_data, dict) and work_item_data:
        lines.extend([
            "",
            "Work item context:",
            f"- title: {_redact(work_item_data.get('title') or '', limit=240)}",
            f"- type: {work_item_data.get('type') or work_item_data.get('kind') or '-'}",
            f"- status: {work_item_data.get('status') or '-'}",
        ])
        if work_item_data.get("summary"):
            lines.append(f"- summary: {_redact(work_item_data['summary'], limit=400)}")
        if work_item_data.get("acceptance"):
            lines.append("- acceptance:")
            for ac in work_item_data["acceptance"][:8]:
                lines.append(f"  - {_redact(ac, limit=200)}")
    if source == "repro_not_reproduced":
        rr = (record.get("meta") or {}).get("repro_result") or {}
        if rr:
            lines.extend([
                "",
                "Automatic reproduction attempt reported `not_reproduced`:",
                f"- commit: {rr.get('commit') or '-'}",
                f"- environment: {_redact(rr.get('environment') or '-', limit=300)}",
                f"- evidence: {_redact(rr.get('evidence') or '-', limit=800)}",
            ])
        action_desc = '"confirm_cannot_reproduce" | "replan" | "hitl"'
        extra_rules = (
            "- Return `confirm_cannot_reproduce` ONLY with `confidence` in `[\"high\", \"medium\"]` and non-empty "
            "`evidence` proving the repro run genuinely executed the reported steps/conditions on the right code.\n"
            "- If the repro evidence is shallow, wrong environment/branch, or inconclusive, return `replan` (with "
            "concrete `plan_adjustment`) or `hitl`."
        )
    else:
        action_desc = '"replan" | "split" | "hitl"'
        extra_rules = (
            "- Return `replan` only if a concrete, safe strategy change can resolve the failure without bypassing any "
            "human gate.\n"
            "- Return `split` only if the task is too broad and can be split into at most 5 bounded subtasks.\n"
            "- Return `hitl` if human decision, credentials, permissions, or manual recovery is needed."
        )
    lines.extend([
        "",
        "Respond with a single fenced JSON block (```json ... ```) matching this schema, with nothing after it:",
        f'{{"action": {action_desc},',
        '  "root_cause": "<concise root-cause diagnosis, <= 400 chars>",',
        '  "evidence": ["<file:line, test name, or trace entry>"],',
        '  "confidence": "high" | "medium" | "low",',
        '  "plan_adjustment": {',
        '    "new_approach": "<concrete strategy change, <= 500 chars>",',
        '    "revised_steps": ["<ordered step>"],',
        '    "avoid": ["<failed approach to stop repeating>"]',
        "  },",
        '  "subtasks": [{"title": "<bounded child task>", "type": "task", "acceptance": ["<check>"], '
        '"repos": [], "depends_on_prev": false}],',
        '  "hitl_gate": "decision" | "credentials" | "permission" | "decision_conflict" | "other",',
        '  "hitl_question": "<standalone question for the owner>",',
        '  "hitl_options": ["<option 1>", "<option 2>"],',
        '  "hitl_recommended": "<one of hitl_options or null>"}',
        extra_rules,
    ])
    return "\n".join(lines)


def parse_diagnose_payload(text: str) -> dict[str, Any] | None:
    """Extract a single fenced JSON object (or bare JSON object) from model stdout text."""
    if not isinstance(text, str) or not text.strip():
        return None
    blocks = re.findall(r"```(?:json)?\s*\n(.*?)\n```", text, re.DOTALL | re.IGNORECASE)
    if not blocks:
        blocks = re.findall(r"```(?:json)?\s*\n(.*?)```", text, re.DOTALL | re.IGNORECASE)
    candidates = list(reversed(blocks)) if blocks else [text.strip()]
    for raw_block in candidates:
        s = raw_block.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    if not blocks and "{" in text and "}" in text:
        try:
            obj = json.loads(text[text.index("{"):text.rindex("}") + 1])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return None


def _has_declared_gate(trace: Any) -> bool:
    for entry in trace or ():
        if isinstance(entry, str) and stops.DECLARED_RE.search(entry):
            return True
    return False


def apply_diagnosis_rails(
    record: dict[str, Any],
    parsed_payload: Any,
    *,
    paused: bool = False,
    open_hitl: bool = False,
    hard_gate: bool = False,
) -> dict[str, Any]:
    """Deterministically enforce safety rails on a diagnostician payload.

    Never trusts model output to bypass caps, low confidence, malformed payloads, or hard gates.
    """
    source = record.get("source") or "run_failed"
    replan_count = int(record.get("replan_count") or 0)
    max_replans = min(MAX_REPLANS_CEILING, max(0, int(record.get("max_replans", 2))))
    meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
    post_merge = bool(meta.get("post_merge_sha") or meta.get("applied_sha"))
    gate_error = record.get("error_code") in HARD_GATE_ERROR_CODES
    declared_gate = _has_declared_gate(record.get("failure_trace"))
    hard_gate_active = bool(paused or open_hitl or hard_gate or post_merge or gate_error or declared_gate)

    if not isinstance(parsed_payload, dict):
        return {
            "action": "hitl",
            "downgraded": True,
            "rail_reason": "malformed_payload",
            "diagnosis": {
                "action": "hitl",
                "root_cause": "Diagnostician output was missing or malformed JSON.",
                "evidence": [],
                "confidence": "low",
                "rail_reason": "malformed_payload",
            },
        }

    raw_action = parsed_payload.get("action")
    root_cause = _redact(parsed_payload.get("root_cause") or "", limit=500).strip()
    confidence = parsed_payload.get("confidence")
    allowed_actions = REPRO_NOT_REPRODUCED_ACTIONS if source == "repro_not_reproduced" else ACTIONS
    raw_evidence = parsed_payload.get("evidence")
    if isinstance(raw_evidence, str) and raw_evidence.strip():
        evidence = [_redact(raw_evidence.strip(), limit=300)]
    elif isinstance(raw_evidence, list):
        evidence = [_redact(e, limit=300).strip() for e in raw_evidence if isinstance(e, str) and e.strip()][:20]
    else:
        evidence = []

    raw_pa = parsed_payload.get("plan_adjustment") if isinstance(parsed_payload.get("plan_adjustment"), dict) else {}
    pa = {
        "new_approach": _redact(raw_pa.get("new_approach") or "", limit=500).strip(),
        "revised_steps": [
            _redact(s, limit=300).strip() for s in (raw_pa.get("revised_steps") or [])
            if isinstance(s, str) and s.strip()
        ][:12],
        "avoid": [
            _redact(s, limit=300).strip() for s in (raw_pa.get("avoid") or [])
            if isinstance(s, str) and s.strip()
        ][:12],
    }

    subtasks = []
    if isinstance(parsed_payload.get("subtasks"), list):
        for st in parsed_payload["subtasks"][:MAX_SUBTASKS]:
            if not isinstance(st, dict):
                continue
            title = _redact(st.get("title") or "", limit=240).strip()
            if not title:
                continue
            stype = st.get("type") if st.get("type") in _SAFE_SUBTASK_TYPES else "task"
            acc = [
                _redact(a, limit=300).strip() for a in (st.get("acceptance") or [])
                if isinstance(a, str) and a.strip()
            ][:10]
            repos = [str(r).strip() for r in (st.get("repos") or []) if isinstance(r, str) and r.strip()][:10]
            subtasks.append({
                "title": title,
                "type": stype,
                "acceptance": acc,
                "repos": repos,
                "depends_on_prev": bool(st.get("depends_on_prev", False)),
            })

    hitl_gate = parsed_payload.get("hitl_gate") if parsed_payload.get("hitl_gate") in HITL_GATES else "other"
    hitl_question = _redact(parsed_payload.get("hitl_question") or "", limit=500).strip() or None
    hitl_options = [
        _redact(o, limit=200).strip() for o in (parsed_payload.get("hitl_options") or [])
        if isinstance(o, str) and o.strip()
    ][:12]
    hitl_rec = _redact(parsed_payload.get("hitl_recommended") or "", limit=200).strip() or None
    if hitl_options and hitl_rec not in hitl_options:
        hitl_rec = None

    rail_reason: str | None = None
    final_action = raw_action if raw_action in allowed_actions else "hitl"
    if raw_action not in allowed_actions:
        rail_reason = "invalid_action"
    elif not root_cause:
        final_action = "hitl"
        rail_reason = "missing_root_cause"
    elif confidence not in ("high", "medium"):
        final_action = "hitl"
        rail_reason = "low_confidence"
    elif hard_gate_active and final_action != "hitl":
        final_action = "hitl"
        rail_reason = (
            "paused" if paused else
            "open_hitl" if open_hitl else
            "post_merge_sha" if post_merge else
            "hard_gate"
        )
    elif final_action in ("replan", "split") and replan_count >= max_replans:
        final_action = "hitl"
        rail_reason = "replan_cap"
    elif source == "repro_not_reproduced" and final_action == "confirm_cannot_reproduce" and not evidence:
        final_action = "hitl"
        rail_reason = "missing_evidence"
    elif final_action == "split" and not subtasks:
        final_action = "hitl"
        rail_reason = "empty_subtasks"

    downgraded = final_action != raw_action
    diag = {
        "action": final_action,
        "root_cause": root_cause or "Diagnostician did not provide a root_cause.",
        "evidence": evidence,
        "confidence": confidence if confidence in CONFIDENCE_LEVELS else "low",
        "plan_adjustment": pa,
        "subtasks": subtasks,
        "hitl_gate": hitl_gate,
        "hitl_question": hitl_question,
        "hitl_options": hitl_options,
        "hitl_recommended": hitl_rec,
        **({"rail_reason": rail_reason} if rail_reason else {}),
    }
    return {
        "action": final_action,
        "downgraded": downgraded,
        "rail_reason": rail_reason,
        "diagnosis": diag,
    }


def _hitl_mod():
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    from core.handoff import hitl  # noqa: PLC0415
    return hitl


def _display_target_label(record: dict[str, Any]) -> str:
    """Return a human-readable label that `hitl.redact` will not mask as `<id>`."""
    meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
    for candidate in (meta.get("ref"), record.get("work_item"), record.get("checkpoint_ref"),
                      record.get("run_id"), record.get("failure_key")):
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        s = candidate.strip()
        if _RAW_RECORD_ID_RE.fullmatch(s):
            continue
        return s
    # Fall back to short non-secret prefix of work_item/run_id rather than `<id>`.
    wi = str(record.get("work_item") or "").strip()
    if wi and _RAW_RECORD_ID_RE.fullmatch(wi):
        prefix, _, rest = wi.partition("-")
        return f"{prefix.upper()}-{rest.split('-')[-1][:8]}"
    return str(record.get("run_id") or record.get("failure_key") or "unknown")


def open_escalation_hitl(
    sr: Path | str,
    record: dict[str, Any],
    *,
    reason: str,
    question: str | None = None,
    options: list[str] | None = None,
    recommended: str | None = None,
    diagnosis: dict[str, Any] | None = None,
    urgency: str | None = None,
    notify_ctx: dict[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Open (or idempotently reuse) a JSONL HITL item for `record` and mark `escalated_hitl`."""
    hitl = _hitl_mod()
    sr_path = Path(sr)
    fkey = record["failure_key"]

    if record.get("hitl_id"):
        try:
            existing = hitl.get(sr_path, record["hitl_id"])
            return existing
        except Exception:  # noqa: BLE001
            pass

    for item in hitl.list_items(sr_path, status=None):
        origin = item.get("origin") or {}
        if origin.get("record_kind") == "failure_triage" and origin.get("ref") == fkey:
            try:
                if load_failure(sr_path, fkey, fail_open=True) is not None and record.get("hitl_id") != item["id"]:
                    update_failure(sr_path, fkey, state="escalated_hitl", hitl_id=item["id"], now=now)
            except Exception:  # noqa: BLE001
                pass
            return item

    wi_ref = record.get("work_item")
    run_id = record.get("run_id")
    meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
    post_merge_sha = meta.get("post_merge_sha") or meta.get("applied_sha")
    eff_urgency = urgency or (
        "blocking" if (post_merge_sha or record.get("error_code") == "run_store") else "normal"
    )
    target_label = _display_target_label(record)
    title_raw = f"Failure escalation for {target_label} ({record.get('error_code') or record.get('source')})"
    body_lines = [
        f"Failure key: {fkey}",
        f"Source: {record.get('source')} | Work item: {wi_ref or '-'} | Run: {run_id or '-'}",
        f"Reason: {_redact(reason, limit=800)}",
    ]
    if post_merge_sha:
        body_lines.append(
            f"Post-merge SHA: {post_merge_sha} (rollback_ref: {meta.get('rollback_ref') or '-'})"
        )
    if record.get("error_detail"):
        body_lines.append(f"Error detail: {_redact(record['error_detail'], limit=800)}")
    trace = record.get("failure_trace") or []
    if trace:
        body_lines.append("Trace:")
        body_lines.extend(f"- {_redact(t, limit=300)}" for t in trace[-8:])
    diag = diagnosis if isinstance(diagnosis, dict) else record.get("diagnosis")
    if isinstance(diag, dict):
        if diag.get("root_cause"):
            body_lines.append(f"Diagnosis: {_redact(diag['root_cause'], limit=500)}")
        if diag.get("rail_reason"):
            body_lines.append(f"Safety rail: {diag['rail_reason']}")
    if question:
        body_lines.append(f"Question: {_redact(question, limit=500)}")

    clean_opts = [_redact(o, limit=200).strip() for o in (options or []) if isinstance(o, str) and o.strip()][:8]
    if not clean_opts:
        clean_opts = ["rollback", "inspect_manual", "cancel"] if post_merge_sha else ["retry", "inspect_manual", "cancel"]
    clean_rec = _redact(recommended, limit=200).strip() if isinstance(recommended, str) and recommended.strip() else None
    if clean_rec not in clean_opts:
        clean_rec = None

    err_code = str(record.get("error_code") or "").strip() or None
    is_hard_gate = bool(
        post_merge_sha
        or record.get("source") == "tick_error"
        or record.get("error_code") in HARD_GATE_ERROR_CODES
    )
    origin_payload = {
        "kind": hitl.ORIGIN_RECORD,
        "record_kind": "failure_triage",
        "ref": fkey,
        "work_item": wi_ref,
        "run_id": run_id,
        "purpose": "failure_escalation",
    }
    ft_payload = {
        "kind": "failure_escalation",
        "failure_key": fkey,
        "work_item_ref": str(wi_ref or ""),
        "run_id": str(run_id or ""),
        "error_code": str(err_code or ""),
        "source": str(record.get("source") or ""),
        "reason": _redact(reason, limit=300),
        "question": _redact(question.strip(), limit=500) if isinstance(question, str) and question.strip() else "",
        "evidence": [_redact(str(e), limit=300) for e in ((diag or {}).get("evidence") or [])[:5]] if isinstance(diag, dict) else [],
    }
    if is_hard_gate:
        item = hitl.request_hard_gate(
            sr_path,
            work_item_id=str(wi_ref or fkey),
            gate="failure_triage",
            hitl_type="permission_admin",
            title=_redact(title_raw, limit=300),
            body="\n".join(body_lines),
            choices=clean_opts,
            recommended=clean_rec,
            urgency=eff_urgency,
            origin=origin_payload,
            payload=ft_payload,
            error_code=err_code,
            run_id=run_id,
            now=now,
        )
    elif isinstance(question, str) and question.strip():
        item = hitl.ask_human(
            sr_path,
            work_item_id=str(wi_ref or fkey),
            questions=[{"question": _redact(question.strip(), limit=500)}],
            hitl_type="permission_admin",
            title=_redact(title_raw, limit=300),
            body="\n".join(body_lines),
            choices=clean_opts,
            recommended=clean_rec,
            urgency=eff_urgency,
            origin=origin_payload,
            payload=ft_payload,
            gate="failure_triage",
            run_id=run_id,
            now=now,
        )
    else:
        ops_rec = hitl.record_ops_recovery(
            sr_path,
            code=err_code or "failure_triage",
            title=_redact(title_raw, limit=300),
            detail="\n".join(body_lines),
            source=f"failure_triage:{record.get('source') or 'unknown'}",
            action="triage",
            work_item_id=str(wi_ref or fkey),
            run_id=run_id,
            dedupe_key=f"failure_triage:{fkey}",
            meta={"failure_key": fkey, "reason": _redact(reason, limit=200)},
            now=now,
        )
        try:
            if load_failure(sr_path, fkey, fail_open=True) is not None:
                update_failure(
                    sr_path,
                    fkey,
                    state="resolved",
                    diagnosis=diag if isinstance(diag, dict) else record.get("diagnosis"),
                    append_trace=[f"ops_recovery: {ops_rec['id']} ({_redact(reason, limit=200)})"],
                    now=now,
                )
        except Exception:  # noqa: BLE001
            pass
        return ops_rec
    try:
        hitl.notify(sr_path, item["id"], **(notify_ctx or {}))
    except Exception:  # noqa: BLE001 - outlet notify failure never loses the HITL item
        pass
    try:
        if load_failure(sr_path, fkey, fail_open=True) is not None:
            update_failure(
                sr_path,
                fkey,
                state="escalated_hitl",
                hitl_id=item["id"],
                diagnosis=diag if isinstance(diag, dict) else record.get("diagnosis"),
                append_trace=[f"escalated_hitl: {item['id']} ({_redact(reason, limit=200)})"],
                now=now,
            )
    except Exception:  # noqa: BLE001 - HITL item already saved even if failure store failed
        pass
    return item
