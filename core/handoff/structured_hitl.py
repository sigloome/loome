"""Structured HITL payload schemas and sanitizers.

Consumers (workbench feed, context audit, UI) read these structured fields directly
instead of running regexes over free-text markdown bodies (D-743674ba).
Standard library only.
"""

from __future__ import annotations

import math
from typing import Any, Callable

REVIEW_STATUSES = ("pass", "fail", "ops_error", "unknown")
APPLY_STATES = ("applied", "not_applied", "warning", "unknown")

# Shared prompt instruction for agents/workers authoring HITL items.
HITL_AUTHORING_GUIDELINES = (
    "When authoring HITL fields for the owner (title, question, why, summary): "
    "always name the referenced task, decision, repository or file in plain human language first "
    "rather than using bare IDs alone (for example, write '决策：工作台单源收口 (D-xxxx)' instead of 'D-xxxx'). "
    "Emit structured fields directly instead of expecting consumers to parse markdown prose: "
    "`denials` (only real permission gate denials: [{tool, denial_class, source, command_prefix|path|url|detail}]), "
    "`apply_status` ({state, code, reason, detail, reasons, review_must_fix, safety_paths, not_applied}), "
    "`review` ({status, code, reason, must_fix_count, must_fix_summary, detail}), and "
    "`git_stats` ([{repo, commit, branch, files_changed, insertions, deletions, shortstat}])."
)


def _clean_str(value: Any, redact: Callable[[Any, int], str], limit: int) -> str:
    if not isinstance(value, str):
        return ""
    s = value.strip()
    return redact(s, limit) if s else ""


def _clean_str_list(value: Any, redact: Callable[[Any, int], str], *, max_items: int = 10, limit: int = 300) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for entry in value:
        s = _clean_str(entry, redact, limit)
        if s:
            out.append(s)
        if len(out) >= max_items:
            break
    return out


def _clean_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    return max(0, int(value))


def normalize_denials(value: Any, redact: Callable[[Any, int], str]) -> list[dict[str, Any]]:
    """Normalize structured permission gate denials. Empty list when absent or invalid."""
    if not isinstance(value, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in value[:50]:
        if not isinstance(entry, dict):
            continue
        tool = _clean_str(entry.get("tool"), redact, 100)
        if not tool:
            continue
        item: dict[str, Any] = {"tool": tool}
        for key in ("denial_class", "class", "source", "command_prefix", "path", "url", "pattern", "target", "detail"):
            cleaned = _clean_str(entry.get(key), redact, 300)
            if cleaned:
                item[key] = cleaned
        out.append(item)
    return out


def normalize_apply_status(value: Any, redact: Callable[[Any, int], str]) -> dict[str, Any] | None:
    """Normalize structured apply/merge status object `{code, reason, detail, ...}`."""
    if not isinstance(value, dict):
        return None
    code = _clean_str(value.get("code"), redact, 80)
    reason = _clean_str(value.get("reason"), redact, 300)
    detail = _clean_str(value.get("detail"), redact, 400)
    raw_state = _clean_str(value.get("state"), redact, 40).lower()
    reasons = _clean_str_list(value.get("reasons"), redact, max_items=10, limit=100)
    review_must_fix = bool(value.get("review_must_fix")) or code == "review_must_fix" or "review_must_fix" in reasons
    safety_paths = bool(value.get("safety_paths")) or code == "safety_paths" or "safety_paths" in reasons
    not_applied = bool(value.get("not_applied")) or raw_state == "not_applied" or review_must_fix
    if raw_state in APPLY_STATES:
        state = raw_state
    elif not_applied:
        state = "not_applied"
    elif safety_paths or code in ("review_malformed", "review_empty", "rebase_conflict", "main_not_synced"):
        state = "warning"
    else:
        state = "unknown"
    if not (code or reason or detail or reasons or review_must_fix or safety_paths or raw_state in APPLY_STATES):
        return None
    if code and code not in reasons and code not in ("ok", "applied", "clean"):
        reasons.insert(0, code)
    return {
        "state": state,
        "code": code or (reasons[0] if reasons else None),
        "reason": reason,
        "detail": detail,
        "reasons": reasons,
        "review_must_fix": review_must_fix,
        "safety_paths": safety_paths,
        "not_applied": not_applied,
    }


def normalize_review(value: Any, redact: Callable[[Any, int], str]) -> dict[str, Any] | None:
    """Normalize structured review verdict `{status, code, reason, must_fix_count, must_fix_summary}`."""
    if not isinstance(value, dict):
        return None
    code = _clean_str(value.get("code"), redact, 80).lower() or None
    raw_status = _clean_str(value.get("status"), redact, 40).lower()
    if raw_status in REVIEW_STATUSES:
        status = raw_status
    elif code == "clean":
        status = "pass"
    elif code in ("malformed", "empty", "review_malformed", "review_empty"):
        status = "ops_error"
    elif code in ("must_fix", "review_must_fix", "mismatch", "incomplete", "error", "failed", "fail"):
        status = "fail"
    else:
        status = "unknown"
    summary = _clean_str_list(value.get("must_fix_summary"), redact, max_items=3, limit=300)
    count = _clean_int(value.get("must_fix_count"))
    if count == 0 and summary:
        count = len(summary)
    reason = _clean_str(value.get("reason"), redact, 300)
    detail = _clean_str(value.get("detail"), redact, 400)
    if not (code or reason or detail or summary or raw_status in REVIEW_STATUSES):
        return None
    return {
        "status": status,
        "code": code,
        "reason": reason,
        "must_fix_count": count,
        "must_fix_summary": summary,
        **({"detail": detail} if detail else {}),
    }


def normalize_git_stats(value: Any, redact: Callable[[Any, int], str]) -> list[dict[str, Any]]:
    """Normalize multi-repo git diff stats so finished runs never depend on surviving worktrees."""
    if not isinstance(value, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in value[:20]:
        if not isinstance(entry, dict):
            continue
        repo = _clean_str(entry.get("repo"), redact, 120)
        if not repo:
            continue
        item: dict[str, Any] = {
            "repo": repo,
            "files_changed": _clean_int(entry.get("files_changed")),
            "insertions": _clean_int(entry.get("insertions")),
            "deletions": _clean_int(entry.get("deletions")),
        }
        for key in ("commit", "branch", "shortstat", "base_ref"):
            cleaned = _clean_str(entry.get(key), redact, 200)
            if cleaned:
                item[key] = cleaned
        if "commits_ahead" in entry and not isinstance(entry.get("commits_ahead"), bool):
            item["commits_ahead"] = _clean_int(entry.get("commits_ahead"))
        out.append(item)
    return out
