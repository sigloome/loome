"""Read-only Desired-vs-Observed delivery drift audit (WI-c03f746a / D-a7075474 Phase 1d).

Standard library only; zero hardcoded tool names and zero natural-language copy heuristics.
Strictly READ-ONLY: never writes to `loome.db`, `runs.db`, HITL stores, `worktree_bindings.json`,
or any git repository, ref, or worktree.

Reuses:
- `ready_reconcile.py` for target-branch resolution, fail-closed 3-tier landing equivalence
  (`ancestor`, `patch_equivalent`, `content_equivalent`), work-item lookup, and HITL loading.
- `worktree_gc.py` for strict read-only binding loading, broken gitfile checks, and worktree
  root discovery.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Callable

import ready_reconcile
import worktree_gc
from core.workflow.run_store import default_db_path

# Drift codes aligned with the runtime drift reconciliation design (Sections 5.4 & 6).
DRIFT_ALL_TARGETS_LANDED = "ALL_TARGETS_LANDED"
DRIFT_PARTIAL_TARGETS_LANDED = "PARTIAL_TARGETS_LANDED"
DRIFT_H4_ACCEPTED_UNCONSUMED = "H4_ACCEPTED_UNCONSUMED"
DRIFT_H4_REWORK_UNCONSUMED = "H4_REWORK_UNCONSUMED"
DRIFT_HEAD_CHANGED_ORPHAN = "HEAD_CHANGED_ORPHAN"
DRIFT_ENV_PREREQ_BLOCKED = "ENV_PREREQ_BLOCKED"
DRIFT_WORK_ITEM_SETTLED_LEFTOVER = "WORK_ITEM_SETTLED_LEFTOVER"
DRIFT_STALE_OR_SELF_REF_BINDING = "STALE_OR_SELF_REF_BINDING"
DRIFT_GHOST_OR_EMPTY = "GHOST_OR_EMPTY"
DRIFT_UNDECIDED = "UNDECIDED"

# Tiered action inventory for Q3 batch owner review.
TIER_1_ARCHIVE = "auto_archive_safe"
TIER_2_ADVANCE = "auto_advance_candidate"
TIER_3_OWNER = "owner_batch_decision"

LANDED_STATUSES = frozenset({"ancestor", "patch_equivalent", "content_equivalent"})
AUDIT_RUN_STATUSES = ("ready", "manual")
# Structural error / wait / escalation codes emitted by self_apply / autopilot.
ENV_PREREQ_CODES = frozenset({
    "main_not_synced",
    "main_dirty",
    "fetch_failed",
    "dirty_main",
    "not_synced",
    "worktree_dirty",
    "environment",
})
EPHEMERAL_TASK_TYPES = frozenset({"prep", "repro"})
ACTIVE_RUN_STATUSES = frozenset({"queued", "running", "waiting", "interrupted"})
DEFAULT_LIMIT = 50
DEFAULT_STALE_BEHIND = 20
MAX_RUNS = 100000


class DeliveryAuditError(Exception):
    def __init__(self, message: str, code: str = "state", **extra: Any):
        super().__init__(message)
        self.code = code
        self.extra = extra or {}


def _utcnow(now: dt.datetime | None = None) -> dt.datetime:
    return (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _open_runs_readonly(db_path: Path) -> tuple[sqlite3.Connection | None, Path | None]:
    """Open `runs.db` strictly read-only without creating files, migrating, or touching WAL/SHM.

    Returns `(conn, tmp_dir)` where `tmp_dir` must be removed after closing `conn` if a live
    non-empty WAL sidecar required copying into a temporary directory.
    """
    if db_path.is_symlink() or db_path.parent.is_symlink():
        raise DeliveryAuditError(f"runs database path is a symlink: {db_path}", "state")
    if not db_path.is_file():
        return None, None
    resolved = db_path.resolve()
    wal_path = Path(f"{resolved}-wal")
    has_live_wal = False
    if wal_path.is_symlink():
        raise DeliveryAuditError(f"runs WAL sidecar is a symlink: {wal_path}", "state")
    if wal_path.is_file():
        try:
            has_live_wal = wal_path.stat().st_size > 0
        except OSError as exc:
            raise DeliveryAuditError(f"cannot stat runs WAL sidecar {wal_path}: {exc}") from exc

    tmp_dir: Path | None = None
    target = resolved
    if has_live_wal:
        tmp_dir = Path(tempfile.mkdtemp(prefix="loome-audit-runs-"))
        target = tmp_dir / resolved.name
        try:
            shutil.copy2(resolved, target)
            shutil.copy2(wal_path, Path(f"{target}-wal"))
        except OSError as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise DeliveryAuditError(f"cannot snapshot runs database for read-only audit: {exc}") from exc
        # Open the isolated throwaway copy without mode=ro so SQLite can recover the WAL index
        # inside tmp_dir, then enforce query_only so no logical writes are permitted.
        try:
            conn = sqlite3.connect(str(target), timeout=10.0)
            conn.execute("PRAGMA query_only = ON")
            conn.row_factory = sqlite3.Row
            return conn, tmp_dir
        except sqlite3.Error as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise DeliveryAuditError(f"cannot open runs database snapshot at {db_path}: {exc}") from exc
    uri = f"{target.as_uri()}?mode=ro&immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn, tmp_dir
    except sqlite3.Error as exc:
        raise DeliveryAuditError(f"cannot open runs database read-only at {db_path}: {exc}") from exc


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    raw = out.get("start_args")
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            out["start_args"] = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            out["start_args"] = {}
    else:
        out["start_args"] = {}
    return out


def _load_runs_readonly(sr: Path, statuses: tuple[str, ...] = AUDIT_RUN_STATUSES) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Return `(matching_status_runs, all_runs_by_id)` using a strictly read-only SQLite connection."""
    db_path = default_db_path(sr)
    conn, tmp_dir = _open_runs_readonly(db_path)
    if conn is None:
        return [], {}
    try:
        placeholders = ",".join("?" for _ in statuses)
        cur = conn.execute(
            f"SELECT * FROM runs WHERE status IN ({placeholders}) ORDER BY updated_at ASC LIMIT ?",
            (*statuses, MAX_RUNS),
        )
        matched = [_row_to_dict(r) for r in cur.fetchall()]
        # Index all runs (including start_args) for binding ephemeral-leftover detection.
        cur_all = conn.execute(
            "SELECT run_id, status, task_type, work_item_ref, start_args FROM runs LIMIT ?",
            (MAX_RUNS,),
        )
        by_id: dict[str, dict[str, Any]] = {}
        for r in cur_all.fetchall():
            d = _row_to_dict(r)
            by_id[str(d["run_id"])] = d
        return matched, by_id
    except sqlite3.Error as exc:
        raise DeliveryAuditError(f"failed to query runs database {db_path}: {exc}") from exc
    finally:
        conn.close()
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _ahead_behind(repo: Path | None, base_ref: str | None, branch_sha: str | None) -> tuple[int | None, int | None]:
    """Compute `(commits_ahead, commits_behind)` read-only via `git rev-list --left-right --count`."""
    if repo is None or not base_ref or not branch_sha:
        return None, None
    lr = ready_reconcile._git(repo, "rev-list", "--left-right", "--count", f"{base_ref}...{branch_sha}")
    if lr is None or lr.returncode != 0:
        return None, None
    parts = lr.stdout.strip().split()
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return int(parts[1]), int(parts[0])
    return None, None


def _latest_h4(run_hitl: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the latest H4 HITL item for a run using the same ordering as `ready_reconcile`."""
    h4_items = [i for i in run_hitl if i.get("gate") == "H4"]
    if not h4_items:
        return None
    _idx, latest = max(
        enumerate(h4_items),
        key=lambda pair: (
            str(pair[1].get("created_at") or ""),
            str(pair[1].get("updated_at") or ""),
            pair[0],
        ),
    )
    return latest


def _env_block_code(row: dict[str, Any], ap: dict[str, Any]) -> str | None:
    """Detect structured environment-prerequisite block codes without text heuristics."""
    candidates: list[Any] = [row.get("error_code"), row.get("wait_reason")]
    auto_accept = ap.get("auto_accept")
    if isinstance(auto_accept, dict):
        candidates.append(auto_accept.get("escalated_reason"))
        candidates.append(auto_accept.get("error_code"))
    self_apply = ap.get("self_apply")
    if isinstance(self_apply, dict):
        candidates.append(self_apply.get("error_code"))
        candidates.append(self_apply.get("reason"))
    for raw in candidates:
        if isinstance(raw, str):
            val = raw.strip()
            if val in ENV_PREREQ_CODES:
                return val
    return None


def _build_target_details(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Build normalized per-repo landing details reusing `ready_reconcile` inspection results."""
    targets: list[dict[str, Any]] = []
    if info["multi"]:
        for ri in info["repo_infos"]:
            repo = ri.get("repo")
            branch_exists = bool(ri.get("branch_exists"))
            branch_absent = bool(ri.get("branch_absent"))
            branch_sha = ri.get("branch_sha")
            base_ref = ri.get("base_ref")
            target_refs = list(ri.get("target_refs") or [])
            if ri.get("is_merged") and ri.get("merge_reason"):
                landing_status = str(ri["merge_reason"])
            elif branch_exists:
                landing_status = "unmerged" if target_refs else "unknown"
            elif branch_absent:
                landing_status = "branch_absent"
            else:
                landing_status = "unknown"
            ahead, behind = (
                _ahead_behind(repo, target_refs[0], branch_sha)
                if (branch_exists and target_refs)
                else (None, None)
            )
            targets.append({
                "repo_name": ri.get("name"),
                "repo": str(repo) if repo is not None else None,
                "branch": ri.get("branch"),
                "branch_exists": branch_exists,
                "branch_sha": branch_sha,
                "target_ref": base_ref,
                "target_refs": target_refs,
                "landing_status": landing_status,
                "merged_into": ri.get("merged_into"),
                "commits_ahead": ahead,
                "commits_behind": behind,
                "is_dirty": bool(ri.get("is_dirty")),
                "clone_exists": bool(ri.get("clone_exists")),
            })
        return targets

    repo = info.get("repo")
    branch = info.get("branch")
    branch_exists = bool(info.get("branch_exists"))
    branch_sha = info.get("branch_sha")
    target_refs = list(info.get("target_refs") or [])
    base_ref = info.get("base_ref")
    merge_reason = info.get("merge_reason")
    merged_into = info.get("merged_into")
    open_non_h4 = [i for i in (info.get("open_hitl") or []) if i.get("gate") != "H4"]
    ap = info.get("ap") or {}
    merge_reason_masked = bool(
        open_non_h4
        or info.get("pending_messages") is None
        or (info.get("pending_messages") or 0) > 0
        or ap.get("self_apply_pending")
    )
    if merge_reason_masked and branch_exists and branch_sha and repo is not None and target_refs and not merge_reason:
        # `ready_reconcile._inspect_run` clears `merge_reason` when a gate masks automatic archival;
        # re-check through the shared isolated helper only in that case.
        obs_git = ap.get("observed_git") if isinstance(ap.get("observed_git"), dict) else None
        if not ready_reconcile._is_zero_commit_branch(branch_sha, ap.get("base"), obs_git):
            is_m, m_reason, m_into = ready_reconcile.check_merged(repo, branch_sha, target_refs)
            if is_m and m_reason:
                merge_reason, merged_into = m_reason, m_into

    if merge_reason in LANDED_STATUSES or merge_reason == "self_apply":
        landing_status = str(merge_reason)
    elif branch_exists:
        landing_status = "unmerged" if target_refs else "unknown"
    elif info.get("branch_absent"):
        landing_status = "branch_absent"
    else:
        landing_status = "unknown"

    ahead, behind = (
        _ahead_behind(repo, target_refs[0], branch_sha)
        if (branch_exists and target_refs)
        else (None, None)
    )
    targets.append({
        "repo_name": repo.name if repo is not None else None,
        "repo": str(repo) if repo is not None else None,
        "branch": branch,
        "branch_exists": branch_exists,
        "branch_sha": branch_sha,
        "target_ref": base_ref,
        "target_refs": target_refs,
        "landing_status": landing_status,
        "merged_into": merged_into,
        "commits_ahead": ahead,
        "commits_behind": behind,
        "is_dirty": bool(info.get("is_dirty")),
        "clone_exists": bool(info.get("wt_exists")),
    })
    return targets


def _valid_branch_heads(info: dict[str, Any]) -> set[str]:
    if info["multi"]:
        return ready_reconcile._valid_branch_heads_for_multi(info["repo_infos"])
    sha = info.get("branch_sha")
    if info.get("branch_exists") and sha:
        return {str(sha)}
    return set()


def _classify_run_record(
    info: dict[str, Any],
    run_hitl: list[dict[str, Any]],
    *,
    stale_behind: int,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    """Classify one run into `(record, unconsumed_h4_entry, superseded_orphan_entry)`."""
    row = info["row"]
    ap = info["ap"]
    run_id = str(info["run_id"])
    targets = _build_target_details(info)
    is_dirty = bool(info.get("is_dirty")) or any(t["is_dirty"] for t in targets)

    landed_targets = [t for t in targets if t["landing_status"] in LANDED_STATUSES]
    unmerged_targets = [t for t in targets if t["landing_status"] == "unmerged"]
    unknown_targets = [t for t in targets if t["landing_status"] == "unknown"]
    present_targets = [t for t in targets if t["branch_exists"]]
    behind_vals = [t["commits_behind"] for t in present_targets if isinstance(t.get("commits_behind"), int)]
    # Fail closed to None when any present target lacks a known commits_behind count.
    max_behind = max(behind_vals) if (present_targets and len(behind_vals) == len(present_targets)) else None
    repo_infos = info.get("repo_infos") or []
    all_repos_resolved = bool(info.get("all_repos_resolved", True))
    has_clone_unmerged = any(bool(ri.get("clone_unmerged")) for ri in repo_infos)
    has_any_clone = bool(info.get("wt_exists")) or any(bool(t["clone_exists"]) for t in targets)
    is_self_applied = bool(ap.get("applied"))
    all_landed = bool(
        all_repos_resolved
        and not unknown_targets
        and not has_clone_unmerged
        and (
            (present_targets and len(landed_targets) == len(present_targets) and not unmerged_targets)
            or (is_self_applied and not present_targets and not has_any_clone)
        )
    )
    partial_landed = bool(info["multi"] and landed_targets and unmerged_targets)

    work_info = info["work_info"]
    work_settled = work_info.get("work_item_status") in ready_reconcile.SETTLED_WORK_STATUSES
    open_hitl = list(info.get("open_hitl") or [])
    open_h4 = [i for i in open_hitl if i.get("gate") == "H4"]
    open_non_h4 = [i for i in open_hitl if i.get("gate") != "H4"]
    pending_msgs = info.get("pending_messages")
    archive_blocked_by_state = bool(
        pending_msgs is None
        or pending_msgs > 0
        or ap.get("self_apply_pending")
    )
    # Match ready_reconcile's `no_distinct_repo` guard so clones without a distinct surviving
    # parent repo are never classified as `auto_archive_safe`.
    if info["multi"]:
        no_distinct_repo = bool(
            (info.get("wt_exists") and not all_repos_resolved)
            or any(
                ri.get("clone_exists") and (
                    ri.get("repo") is None
                    or (ri.get("clone_path") is not None and ri["repo"].resolve() == ri["clone_path"].resolve())
                )
                for ri in repo_infos
            )
        )
    else:
        wt_path = info.get("wt_path")
        repo = info.get("repo")
        no_distinct_repo = bool(
            info.get("wt_exists")
            and wt_path is not None
            and not info.get("wt_is_main")
            and (repo is None or repo.resolve() == wt_path.resolve())
        )
    latest_h4 = _latest_h4(run_hitl)
    valid_heads = _valid_branch_heads(info)
    h4_summary: dict[str, Any] | None = None
    unconsumed_h4_entry: dict[str, Any] | None = None
    superseded_entry: dict[str, Any] | None = None

    env_code = _env_block_code(row, ap)
    is_ghost = bool(
        (info.get("classification") == "ghost"
         or (not info.get("branch") and not info.get("wt_exists") and info.get("repo") is None and not info["multi"]))
        and not has_clone_unmerged
        and not has_any_clone
        and (env_code is None or work_settled)
    )

    if latest_h4 is not None:
        bound_head = (latest_h4.get("binding") or {}).get("branch_head")
        head_matches = (not bound_head) or (bool(valid_heads) and str(bound_head) in valid_heads)
        h4_summary = {
            "id": latest_h4.get("id"),
            "status": latest_h4.get("status"),
            "answer": latest_h4.get("answer"),
            "consumed": bool(latest_h4.get("consumed")),
            "close_reason": latest_h4.get("close_reason"),
            "branch_head": bound_head,
            "head_matches": head_matches,
            "updated_at": latest_h4.get("updated_at"),
        }
        is_closed = latest_h4.get("status") == "closed"
        ans = latest_h4.get("answer")
        if is_closed and ans in ("accept", "rework") and not latest_h4.get("consumed"):
            unconsumed_h4_entry = {
                "hitl_id": latest_h4.get("id"),
                "run_id": run_id,
                "work_item_ref": work_info.get("work_item_ref") or row.get("work_item_ref"),
                "answer": ans,
                "consumed": False,
                "head_matches": head_matches,
                "max_commits_behind": max_behind,
                "branch": info.get("branch"),
                "repo": str(info["repo"]) if info.get("repo") is not None else None,
                "updated_at": latest_h4.get("updated_at"),
            }
        elif (
            is_closed
            and latest_h4.get("close_reason") == "superseded"
            and not open_h4
            and not all_landed
            and not work_settled
            and not is_ghost
        ):
            superseded_entry = {
                "hitl_id": latest_h4.get("id"),
                "run_id": run_id,
                "work_item_ref": work_info.get("work_item_ref") or row.get("work_item_ref"),
                "close_reason": "superseded",
                "branch_head": bound_head,
                "current_heads": sorted(valid_heads),
                "max_commits_behind": max_behind,
                "branch": info.get("branch"),
                "repo": str(info["repo"]) if info.get("repo") is not None else None,
                "updated_at": latest_h4.get("updated_at"),
            }

    drift_codes: list[str] = []
    if all_landed:
        drift_codes.append(DRIFT_ALL_TARGETS_LANDED)
    if work_settled:
        drift_codes.append(DRIFT_WORK_ITEM_SETTLED_LEFTOVER)
    if unconsumed_h4_entry is not None:
        if unconsumed_h4_entry["answer"] == "accept":
            drift_codes.append(DRIFT_H4_ACCEPTED_UNCONSUMED)
        elif unconsumed_h4_entry["answer"] == "rework":
            drift_codes.append(DRIFT_H4_REWORK_UNCONSUMED)
    if is_ghost and not open_hitl:
        drift_codes.append(DRIFT_GHOST_OR_EMPTY)
    if superseded_entry is not None:
        drift_codes.append(DRIFT_HEAD_CHANGED_ORPHAN)
    if env_code is not None and not all_landed:
        drift_codes.append(DRIFT_ENV_PREREQ_BLOCKED)
    if partial_landed:
        drift_codes.append(DRIFT_PARTIAL_TARGETS_LANDED)
    if not drift_codes:
        drift_codes.append(DRIFT_UNDECIDED)

    primary = drift_codes[0]
    if primary == DRIFT_ALL_TARGETS_LANDED:
        has_unconsumed_rework = bool(
            not work_settled
            and unconsumed_h4_entry is not None
            and unconsumed_h4_entry.get("answer") == "rework"
        )
        if archive_blocked_by_state or open_non_h4 or no_distinct_repo or has_unconsumed_rework:
            tier = TIER_3_OWNER
            recommended_action = "owner_review_blocked_archive"
        else:
            tier = TIER_1_ARCHIVE
            recommended_action = "backup_and_archive"
    elif primary == DRIFT_WORK_ITEM_SETTLED_LEFTOVER:
        if archive_blocked_by_state or open_hitl or no_distinct_repo:
            tier = TIER_3_OWNER
            recommended_action = "owner_review_blocked_archive"
        else:
            tier = TIER_1_ARCHIVE
            recommended_action = "backup_and_archive"
    elif primary == DRIFT_GHOST_OR_EMPTY:
        if archive_blocked_by_state:
            tier = TIER_3_OWNER
            recommended_action = "owner_review_blocked_archive"
        else:
            tier = TIER_1_ARCHIVE
            recommended_action = "backup_and_archive"
    elif primary == DRIFT_H4_ACCEPTED_UNCONSUMED:
        head_matches = bool(unconsumed_h4_entry and unconsumed_h4_entry.get("head_matches"))
        accepted_blocked = bool(
            not all_repos_resolved
            or unknown_targets
            or has_clone_unmerged
            or archive_blocked_by_state
            or open_hitl
        )
        if (
            not present_targets
            and not has_any_clone
            and head_matches
            and env_code is None
            and not accepted_blocked
        ):
            tier = TIER_1_ARCHIVE
            recommended_action = "archive_accepted"
        elif not head_matches:
            tier = TIER_3_OWNER
            recommended_action = "owner_decide_head_moved_accepted"
        elif accepted_blocked:
            tier = TIER_3_OWNER
            recommended_action = "owner_review_blocked_archive"
        elif max_behind is not None and max_behind <= stale_behind:
            tier = TIER_2_ADVANCE
            recommended_action = "apply_or_integrate_accepted"
        else:
            tier = TIER_3_OWNER
            recommended_action = "owner_decide_stale_accepted"
    elif primary == DRIFT_ENV_PREREQ_BLOCKED:
        env_blocked_by_state = bool(open_hitl or archive_blocked_by_state)
        is_branchless_single = bool(not info.get("branch") and not info["multi"])
        can_requeue_env = bool(
            not env_blocked_by_state
            and not has_clone_unmerged
            and (
                (is_branchless_single and max_behind is None)
                or (
                    all_repos_resolved
                    and not unknown_targets
                    and max_behind is not None
                    and max_behind <= stale_behind
                )
            )
        )
        if can_requeue_env:
            tier = TIER_2_ADVANCE
            recommended_action = "requeue_after_env_recovery"
        elif env_blocked_by_state:
            tier = TIER_3_OWNER
            recommended_action = "owner_review_blocked_archive"
        else:
            tier = TIER_3_OWNER
            recommended_action = "owner_decide_stale_env_blocked"
    elif primary == DRIFT_HEAD_CHANGED_ORPHAN:
        orphan_blocked_by_state = bool(open_hitl or archive_blocked_by_state)
        can_reconcile_orphan = bool(
            not orphan_blocked_by_state
            and not has_clone_unmerged
            and present_targets
            and all_repos_resolved
            and not unknown_targets
            and max_behind is not None
            and max_behind <= stale_behind
        )
        if can_reconcile_orphan:
            tier = TIER_2_ADVANCE
            recommended_action = "reconcile_new_head"
        elif orphan_blocked_by_state:
            tier = TIER_3_OWNER
            recommended_action = "owner_review_blocked_archive"
        else:
            tier = TIER_3_OWNER
            recommended_action = "owner_decide_stale_orphan"
    elif primary == DRIFT_H4_REWORK_UNCONSUMED:
        rework_head_matches = bool(unconsumed_h4_entry and unconsumed_h4_entry.get("head_matches"))
        can_auto_rework = bool(
            present_targets
            and rework_head_matches
            and all_repos_resolved
            and not unknown_targets
            and not has_clone_unmerged
            and not archive_blocked_by_state
            and not open_hitl
            and max_behind is not None
            and max_behind <= stale_behind
        )
        if can_auto_rework:
            tier = TIER_2_ADVANCE
            recommended_action = "rematerialize_and_rework"
        else:
            tier = TIER_3_OWNER
            recommended_action = "owner_decide_redo_or_abandon"
    elif primary == DRIFT_PARTIAL_TARGETS_LANDED:
        tier = TIER_3_OWNER
        recommended_action = "settle_landed_repos_review_remaining"
    else:
        tier = TIER_3_OWNER
        recommended_action = "owner_review_undecided"

    if is_dirty and tier in (TIER_1_ARCHIVE, TIER_2_ADVANCE):
        tier = TIER_3_OWNER
        recommended_action = "preserve_dirty_worktree_owner_review"

    record: dict[str, Any] = {
        "run_id": run_id,
        "status": row.get("status"),
        "work_item_ref": work_info.get("work_item_ref") or row.get("work_item_ref"),
        "work_item_status": work_info.get("work_item_status"),
        "parent_ref": work_info.get("parent_ref"),
        "branch": info.get("branch"),
        "multi": bool(info["multi"]),
        "is_dirty": is_dirty,
        "wt_exists": bool(info.get("wt_exists")),
        "primary_drift": primary,
        "drift_codes": drift_codes,
        "tier": tier,
        "recommended_action": recommended_action,
        "max_commits_behind": max_behind,
        "env_block_code": env_code,
        "reconcile_classification": info.get("classification"),
        "hitl_status": info.get("hitl_status"),
        "open_hitl_ids": [i.get("id") for i in open_hitl if i.get("id")],
        "h4": h4_summary,
        "targets": targets,
        "updated_at": row.get("updated_at"),
    }
    return record, unconsumed_h4_entry, superseded_entry


def _audit_bindings(sr: Path, runs_by_id: dict[str, dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    """Audit `worktree_bindings.json` for self-referential, missing, and ephemeral entries."""
    try:
        bindings = worktree_gc._load_bindings_strict(sr)  # noqa: SLF001
    except worktree_gc.WorktreeGcError as exc:
        raise DeliveryAuditError(str(exc), "state") from exc
    anomalies: list[dict[str, Any]] = []
    counts = {
        "total": len(bindings),
        "self_referential": 0,
        "missing_directory": 0,
        "ephemeral_leftover": 0,
        "anomaly_count": 0,
    }
    for path_key, entry in sorted(bindings.items()):
        wt_path_str = entry.get("path") if isinstance(entry.get("path"), str) else path_key
        repo_str = entry.get("repo") if isinstance(entry.get("repo"), str) else ""
        wt_path = Path(wt_path_str).expanduser()
        missing = not wt_path.is_dir()

        try:
            wt_res = str(wt_path.resolve())
        except OSError:
            wt_res = wt_path_str
        self_ref = worktree_gc._is_binding_self_ref(entry, wt_res)  # noqa: SLF001

        run_id = entry.get("run_id")
        ephemeral = False
        if isinstance(run_id, str) and run_id in runs_by_id:
            r = runs_by_id[run_id]
            ap = r.get("start_args", {}).get("autopilot")
            ap_dict = ap if isinstance(ap, dict) else {}
            is_ephemeral_run = bool(
                ap_dict.get("prep") or ap_dict.get("repro") or r.get("task_type") in EPHEMERAL_TASK_TYPES
            )
            if is_ephemeral_run and str(r.get("status") or "") not in ACTIVE_RUN_STATUSES:
                ephemeral = True

        reasons: list[str] = []
        if self_ref:
            reasons.append("self_referential")
            counts["self_referential"] += 1
        if missing:
            reasons.append("missing_directory")
            counts["missing_directory"] += 1
        if ephemeral:
            reasons.append("ephemeral_leftover")
            counts["ephemeral_leftover"] += 1
        if not reasons:
            continue

        counts["anomaly_count"] += 1
        if missing or ephemeral:
            tier = TIER_1_ARCHIVE
            action = "unbind_stale_binding"
        else:
            tier = TIER_2_ADVANCE
            action = "repair_parent_repo_binding"
        anomalies.append({
            "path": wt_path_str,
            "repo": repo_str or None,
            "run_id": run_id,
            "work_item_ref": entry.get("work_item_ref"),
            "branch": entry.get("branch"),
            "drift_code": DRIFT_STALE_OR_SELF_REF_BINDING,
            "anomalies": reasons,
            "tier": tier,
            "recommended_action": action,
        })
    return bindings, counts, anomalies


def _is_git_worktree_dir(path: Path) -> tuple[bool, bool | None]:
    """Return `(is_worktree_dir, gitdir_target_ok)` reusing `worktree_gc._is_broken_gitfile`."""
    git_marker = path / ".git"
    if git_marker.is_symlink():
        return False, None
    if git_marker.is_file():
        broken, _reason = worktree_gc._is_broken_gitfile(path)  # noqa: SLF001
        return True, not broken
    if git_marker.is_dir():
        return True, True
    return False, None


def _scan_root_worktrees(
    root: Path,
    bound_resolved: set[str],
    main_repo_roots: set[str],
    *,
    max_depth: int = 3,
) -> dict[str, Any]:
    """Summarize bound/unbound/broken git worktrees under one root directory (bounded depth)."""
    stats = {
        "root": str(root),
        "exists": root.is_dir(),
        "total": 0,
        "bound": 0,
        "unbound": 0,
        "broken_gitdir": 0,
    }
    if not root.is_dir() or root.is_symlink():
        return stats
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth >= max_depth:
            continue
        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue
        for ent in entries:
            try:
                if ent.name.startswith(".git") or not ent.is_dir(follow_symlinks=False):
                    continue
                cand = Path(ent.path)
                is_wt, gd_ok = _is_git_worktree_dir(cand)
                if not is_wt:
                    if depth + 1 < max_depth:
                        stack.append((cand, depth + 1))
                    continue
                res = str(cand.resolve())
                if res in main_repo_roots:
                    continue
                stats["total"] += 1
                if gd_ok is False:
                    stats["broken_gitdir"] += 1
                if res in bound_resolved:
                    stats["bound"] += 1
                else:
                    stats["unbound"] += 1
            except OSError:
                continue
    return stats


def _audit_unbound_worktrees(
    sr: Path,
    bindings: dict[str, dict[str, Any]],
    *,
    roots: list[str | Path] | None = None,
    adapters_root: Path | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Read-only summary of external/unbound worktrees across discovered and explicit roots."""
    try:
        discovered, main_repo_roots, _registered = worktree_gc.discover_roots(
            sr,
            roots=roots,
            adapters_root=adapters_root,
            home=home,
            bindings=bindings,
        )
    except worktree_gc.WorktreeGcError as exc:
        raise DeliveryAuditError(str(exc), "state") from exc

    explicit_root_keys: set[str] = set()
    for r in roots or []:
        try:
            explicit_root_keys.add(str(Path(r).expanduser().resolve()))
        except OSError:
            explicit_root_keys.add(str(Path(r).expanduser()))

    # Never treat self-referential autopilot clone paths as main repos when scanning roots.
    for path_key, entry in bindings.items():
        wt_str = entry.get("path") if isinstance(entry.get("path"), str) else path_key
        try:
            wt_res = str(Path(wt_str).expanduser().resolve())
        except OSError:
            continue
        if worktree_gc._is_binding_self_ref(entry, wt_res):  # noqa: SLF001
            main_repo_roots.discard(wt_res)

    bound_resolved: set[str] = set()
    for path_key, entry in bindings.items():
        wt_str = entry.get("path") if isinstance(entry.get("path"), str) else path_key
        try:
            bound_resolved.add(str(Path(wt_str).expanduser().resolve()))
        except OSError:
            bound_resolved.add(wt_str)

    # Also include <sr>/autopilot/worktrees if present so orphaned clones are visible.
    ap_wt_root = sr / "autopilot" / "worktrees"
    seen_roots: set[str] = set()
    scan_roots: list[Path] = []
    for r in [*discovered, ap_wt_root]:
        try:
            key = str(r.resolve())
        except OSError:
            key = str(r)
        if key not in seen_roots:
            seen_roots.add(key)
            scan_roots.append(r)

    by_root: list[dict[str, Any]] = []
    total = 0
    bound_count = 0
    unbound_count = 0
    broken_count = 0
    for r in scan_roots:
        info = _scan_root_worktrees(r, bound_resolved, main_repo_roots)
        try:
            r_key = str(r.resolve())
        except OSError:
            r_key = str(r)
        if info["total"] == 0 and r_key not in explicit_root_keys:
            continue
        by_root.append(info)
        total += info["total"]
        bound_count += info["bound"]
        unbound_count += info["unbound"]
        broken_count += info["broken_gitdir"]
    by_root.sort(key=lambda x: (-x["unbound"], x["root"]))
    return {
        "total": total,
        "bound_count": bound_count,
        "unbound_count": unbound_count,
        "broken_gitdir_count": broken_count,
        "by_root": by_root,
    }


def _cap_list(items: list[dict[str, Any]], limit: int | None) -> tuple[list[dict[str, Any]], bool]:
    if limit is None or limit <= 0 or len(items) <= limit:
        return items, False
    return items[:limit], True


def audit(
    state_root: Path | str,
    *,
    db: Any = None,
    resolve_repo: Callable[[str], Path | None] | None = None,
    roots: list[str | Path] | None = None,
    limit: int | None = DEFAULT_LIMIT,
    stale_behind: int = DEFAULT_STALE_BEHIND,
    adapters_root: Path | None = None,
    home: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Run a strictly read-only delivery drift audit and return a structured report."""
    sr = Path(state_root).expanduser()
    if not sr.is_dir():
        raise DeliveryAuditError(f"state root does not exist: {sr}", "usage")
    if stale_behind < 0:
        raise DeliveryAuditError("--stale-behind must be >= 0", "usage")
    if limit is not None and limit <= 0:
        raise DeliveryAuditError("--limit must be a positive integer (or pass --all)", "usage")

    ts = _iso(_utcnow(now))
    runs, all_runs_by_id = _load_runs_readonly(sr, AUDIT_RUN_STATUSES)
    hitl_map = ready_reconcile._hitl_by_run(sr)
    work_index = ready_reconcile._WorkIndex(db)

    run_records: list[dict[str, Any]] = []
    unconsumed_h4: list[dict[str, Any]] = []
    superseded_orphans: list[dict[str, Any]] = []
    drift_counts: dict[str, int] = {}
    status_counts = {s: 0 for s in AUDIT_RUN_STATUSES}
    tier_items: dict[str, list[dict[str, Any]]] = {
        TIER_1_ARCHIVE: [],
        TIER_2_ADVANCE: [],
        TIER_3_OWNER: [],
    }

    for row in runs:
        st = str(row.get("status") or "")
        if st in status_counts:
            status_counts[st] += 1
        info = ready_reconcile._inspect_run(sr, row, work_index, hitl_map, resolve_repo)
        rec, unconsumed, orphan = _classify_run_record(
            info,
            hitl_map.get(str(row["run_id"]), []),
            stale_behind=stale_behind,
        )
        run_records.append(rec)
        if unconsumed is not None:
            unconsumed_h4.append(unconsumed)
        if orphan is not None:
            superseded_orphans.append(orphan)
        for code in rec["drift_codes"]:
            drift_counts[code] = drift_counts.get(code, 0) + 1
        tier_items[rec["tier"]].append({
            "kind": "run",
            "id": rec["run_id"],
            "status": rec["status"],
            "work_item_ref": rec["work_item_ref"],
            "branch": rec["branch"],
            "primary_drift": rec["primary_drift"],
            "drift_codes": rec["drift_codes"],
            "recommended_action": rec["recommended_action"],
            "max_commits_behind": rec["max_commits_behind"],
        })

    bindings, binding_counts, binding_anomalies = _audit_bindings(sr, all_runs_by_id)
    if binding_counts["anomaly_count"] > 0:
        drift_counts[DRIFT_STALE_OR_SELF_REF_BINDING] = (
            drift_counts.get(DRIFT_STALE_OR_SELF_REF_BINDING, 0) + binding_counts["anomaly_count"]
        )
    for b in binding_anomalies:
        tier_items[b["tier"]].append({
            "kind": "binding",
            "id": b["path"],
            "run_id": b["run_id"],
            "work_item_ref": b["work_item_ref"],
            "branch": b["branch"],
            "primary_drift": b["drift_code"],
            "anomalies": b["anomalies"],
            "recommended_action": b["recommended_action"],
        })

    unbound = _audit_unbound_worktrees(
        sr,
        bindings,
        roots=roots,
        adapters_root=adapters_root,
        home=home,
    )

    unconsumed_rework = sum(1 for u in unconsumed_h4 if u["answer"] == "rework")
    unconsumed_accept = sum(1 for u in unconsumed_h4 if u["answer"] == "accept")

    tier_counts = {k: len(v) for k, v in tier_items.items()}
    capped_runs, trunc_runs = _cap_list(run_records, limit)
    capped_t1, trunc_t1 = _cap_list(tier_items[TIER_1_ARCHIVE], limit)
    capped_t2, trunc_t2 = _cap_list(tier_items[TIER_2_ADVANCE], limit)
    capped_t3, trunc_t3 = _cap_list(tier_items[TIER_3_OWNER], limit)
    capped_h4, trunc_h4 = _cap_list(unconsumed_h4, limit)
    capped_orphans, trunc_orphans = _cap_list(superseded_orphans, limit)
    capped_b, trunc_b = _cap_list(binding_anomalies, limit)

    return {
        "schema": 1,
        "read_only": True,
        "audited_at": ts,
        "state_root": str(sr),
        "stale_behind_threshold": stale_behind,
        "summary": {
            "runs_scanned": len(run_records),
            "runs_by_status": status_counts,
            "drift_counts": dict(sorted(drift_counts.items())),
            "tier_counts": tier_counts,
            "unconsumed_h4": {
                "total": len(unconsumed_h4),
                "rework": unconsumed_rework,
                "accept": unconsumed_accept,
            },
            "superseded_orphans": len(superseded_orphans),
            "bindings": binding_counts,
            "unbound_worktrees": {
                "total": unbound["total"],
                "bound_count": unbound["bound_count"],
                "unbound_count": unbound["unbound_count"],
                "broken_gitdir_count": unbound["broken_gitdir_count"],
            },
        },
        "tiers": {
            TIER_1_ARCHIVE: capped_t1,
            TIER_2_ADVANCE: capped_t2,
            TIER_3_OWNER: capped_t3,
        },
        "runs": capped_runs,
        "unconsumed_h4": capped_h4,
        "superseded_orphans": capped_orphans,
        "bindings_anomalies": capped_b,
        "unbound_worktrees": unbound,
        "truncated": {
            "runs": trunc_runs,
            TIER_1_ARCHIVE: trunc_t1,
            TIER_2_ADVANCE: trunc_t2,
            TIER_3_OWNER: trunc_t3,
            "unconsumed_h4": trunc_h4,
            "superseded_orphans": trunc_orphans,
            "bindings_anomalies": trunc_b,
        },
    }


def format_text(report: dict[str, Any]) -> str:
    """Render a concise human-readable audit report with verdict and next command."""
    s = report["summary"]
    lines = [
        f"Delivery Drift Audit (read-only) — {report['audited_at']}",
        f"State root: {report['state_root']}",
        f"Runs scanned: {s['runs_scanned']} (ready={s['runs_by_status'].get('ready', 0)}, manual={s['runs_by_status'].get('manual', 0)})",
        f"Unconsumed H4: {s['unconsumed_h4']['total']} (rework={s['unconsumed_h4']['rework']}, accept={s['unconsumed_h4']['accept']})",
        f"Superseded H4 orphans: {s['superseded_orphans']}",
        (
            f"Bindings: total={s['bindings']['total']}, anomalies={s['bindings']['anomaly_count']} "
            f"(self_ref={s['bindings']['self_referential']}, missing={s['bindings']['missing_directory']}, "
            f"ephemeral={s['bindings']['ephemeral_leftover']})"
        ),
        (
            f"Worktrees: total={s['unbound_worktrees']['total']}, bound={s['unbound_worktrees']['bound_count']}, "
            f"unbound={s['unbound_worktrees']['unbound_count']}, broken={s['unbound_worktrees']['broken_gitdir_count']}"
        ),
        "",
        "Tiers:",
        f"  1. {TIER_1_ARCHIVE}: {s['tier_counts'].get(TIER_1_ARCHIVE, 0)}",
        f"  2. {TIER_2_ADVANCE}: {s['tier_counts'].get(TIER_2_ADVANCE, 0)}",
        f"  3. {TIER_3_OWNER}: {s['tier_counts'].get(TIER_3_OWNER, 0)}",
    ]
    if s["drift_counts"]:
        lines.append("")
        lines.append("Drift codes:")
        for code, count in s["drift_counts"].items():
            lines.append(f"  {code}: {count}")
    by_root = report.get("unbound_worktrees", {}).get("by_root") or []
    if by_root:
        lines.append("")
        lines.append("Worktree roots:")
        for r in by_root:
            lines.append(f"  {r['root']}: total={r['total']}, unbound={r['unbound']}, bound={r['bound']}, broken={r['broken_gitdir']}")
    if any(report.get("truncated", {}).values()):
        lines.append("")
        lines.append("Output truncated. Run with --all for full records.")
    total_findings = (
        sum(s["tier_counts"].values())
        + s["unbound_worktrees"]["unbound_count"]
        + s["unbound_worktrees"]["broken_gitdir_count"]
    )
    lines.append("")
    if total_findings == 0:
        lines.append("Verdict: CLEAN (no delivery drift detected)")
    else:
        lines.append("Verdict: DRIFT_DETECTED (read-only; no state was modified)")
        lines.append("Next: review tiered items with `delivery.py delivery audit --format json --all`")
    return "\n".join(lines) + "\n"
