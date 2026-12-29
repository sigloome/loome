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

REVIEW_OPS_ERROR_CODES = frozenset({
    "malformed", "empty", "quota", "timeout", "unavailable",
    "review_malformed", "review_empty", "review_quota", "review_timeout", "review_unavailable",
})

# Single source of truth for OPS / prepare / infra error codes shared across hitl, autopilot,
# workbench, and UI consumers (D-48e5a70c).
OPS_ERROR_CODES = REVIEW_OPS_ERROR_CODES | frozenset({
    "ops_error",
    "ops_recovery",
    "intake_start_failed",
    "clone_failed",
    "branch_exists",
    "runner",
    "main_not_synced",
    "main_moved",
    "main_dirty",
    "prepare_failed",
    "hitl_admission_denied",
    "rebase_conflict",
    "check_timeout",
    "fetch_failed",
    "fetch_retries_exhausted",
    "model_not_found",
    "pool_disabled",
    "env_unhealthy",
    "stranded_recovery_exhausted",
})

FAIL_CODES = frozenset({
    "must_fix", "mismatch", "incomplete", "error", "failed", "fail",
    "review_must_fix", "review_mismatch", "review_incomplete", "review_error", "review_failed",
})

OPS_ERROR_REASONS = {
    "malformed": "评审器输出格式异常（未返回合法 JSON 结论）",
    "empty": "评审器未返回有效结论",
    "quota": "评审器配额不足",
    "timeout": "评审器超时",
    "unavailable": "评审器暂不可用",
    "intake_start_failed": "工作项启动失败",
    "clone_failed": "工作目录克隆失败",
    "branch_exists": "目标分支已存在",
    "runner": "运行器执行异常",
    "main_not_synced": "主干分支未同步",
    "main_moved": "主干分支已推进，需要变基",
    "main_dirty": "主干工作区存在未提交改动",
    "prepare_failed": "运行目录准备失败",
    "hitl_admission_denied": "HITL 准入被拒绝（已转入系统恢复队列）",
    "rebase_conflict": "变基冲突",
    "check_timeout": "检查超时",
    "fetch_failed": "拉取远端失败",
    "fetch_retries_exhausted": "拉取远端重试耗尽",
    "model_not_found": "模型不可用",
    "pool_disabled": "配额池已禁用",
    "env_unhealthy": "运行环境或配额池暂不可用",
    "stranded_recovery_exhausted": "孤立分支自动恢复重试耗尽",
}

def classify_review_code(code: str | None) -> str:
    """Canonical review code -> status mapping shared across hitl, acceptance and feed."""
    if not isinstance(code, str):
        return "unknown"
    norm = code.strip().lower()
    if norm in ("clean", "pass", "passed", "accepted_agent"):
        return "pass"
    if norm in REVIEW_OPS_ERROR_CODES or norm == "ops_error":
        return "ops_error"
    if norm in FAIL_CODES:
        return "fail"
    return "unknown"


def ops_error_reason(code: str | None) -> str:
    """Return human-readable reason for an ops_error review code (bare or review_-prefixed)."""
    if not isinstance(code, str):
        return ""
    norm = code.strip().lower()
    bare = norm[7:] if norm.startswith("review_") else norm
    return OPS_ERROR_REASONS.get(bare, "")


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
    for entry in value:
        if len(out) >= 50:
            break
        if not isinstance(entry, dict):
            continue
        tool = _clean_str(entry.get("tool"), redact, 100)
        if not tool:
            continue
        item: dict[str, Any] = {"tool": tool}
        for key in ("kind", "path_class", "denial_class", "class", "source", "command_prefix", "path", "url", "pattern", "target", "detail"):
            cleaned = _clean_str(entry.get(key), redact, 300)
            if cleaned:
                item[key] = cleaned
        out.append(item)
    return out


def normalize_apply_status(value: Any, redact: Callable[[Any, int], str]) -> dict[str, Any] | None:
    """Normalize structured apply/merge status object `{code, reason, detail, ...}`."""
    if not isinstance(value, dict):
        return None
    code = _clean_str(value.get("code"), redact, 80).lower()
    reason = _clean_str(value.get("reason"), redact, 300)
    detail = _clean_str(value.get("detail"), redact, 400)
    raw_state = _clean_str(value.get("state"), redact, 40).lower()
    reasons = [s.lower() for s in _clean_str_list(value.get("reasons"), redact, max_items=10, limit=100)]
    if not code and reasons:
        code = reasons[0]
    all_codes = {c for c in (code, *reasons) if c}
    refusal_codes = {"safety_path_requires_human", "check_failed", "check_timeout"}
    warning_codes = set(OPS_ERROR_CODES) | {"rebase_conflict", "main_not_synced"}
    review_must_fix = bool(value.get("review_must_fix")) or "review_must_fix" in all_codes
    safety_paths = (
        bool(value.get("safety_paths"))
        or "safety_paths" in all_codes
        or "safety_path_requires_human" in all_codes
    )
    not_applied = (
        bool(value.get("not_applied"))
        or raw_state == "not_applied"
        or review_must_fix
        or bool(all_codes & refusal_codes)
    )
    if raw_state in APPLY_STATES:
        state = raw_state
    elif not_applied:
        state = "not_applied"
    elif safety_paths or bool(all_codes & warning_codes):
        state = "warning"
    elif code in ("ok", "applied", "clean"):
        state = "applied"
    else:
        state = "unknown"
    if not (code or reason or detail or reasons or review_must_fix or safety_paths or not_applied or raw_state in APPLY_STATES):
        return None
    if code and code not in reasons and code not in ("ok", "applied", "clean"):
        reasons = [code, *reasons][:10]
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
    if raw_status in REVIEW_STATUSES and raw_status != "unknown":
        status = raw_status
    else:
        status = classify_review_code(code)
    summary = _clean_str_list(value.get("must_fix_summary"), redact, max_items=3, limit=300)
    count = _clean_int(value.get("must_fix_count"))
    if count == 0 and summary:
        count = len(summary)
    reason = _clean_str(value.get("reason"), redact, 300) or (ops_error_reason(code) if status == "ops_error" else "")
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
    for entry in value:
        if len(out) >= 20:
            break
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
        ca = entry.get("commits_ahead")
        if isinstance(ca, (int, float)) and not isinstance(ca, bool) and math.isfinite(ca):
            item["commits_ahead"] = max(0, int(ca))
        out.append(item)
    return out
