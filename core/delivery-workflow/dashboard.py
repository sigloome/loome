"""Unified workbench dashboard view-model (`delivery.py status --view dashboard`).

Projects the read-only landscape snapshot (autopilot, runs, HITL, stops, iterations, intake, quota)
plus optional `<state-root>/evolve/brief.json` and `results.tsv` into an actionability-first JSON
view-model for the local web UI and external workbench clients. Python standard library only; no tool names.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import landscape

URGENCY_ORDER = {"blocking": 0, "normal": 1}
ACTIVE_RUN_STATUSES = ("queued", "running", "waiting", "ready", "manual", "failed")


def _is_notice(item: dict) -> bool:
    """Return True for informational digests that should stay out of `needs_me`."""
    origin = item.get("origin") or {}
    if origin.get("kind") == "notice":
        return True
    choices = item.get("choices") or []
    if not choices and not item.get("gate") and not item.get("hard_gate") and item.get("urgency") != "blocking":
        return True
    return False


def _run_summary(run: dict) -> dict:
    return {
        "run_id": run.get("run_id"),
        "kind": run.get("kind"),
        "status": run.get("status"),
        "intake_ref": run.get("intake_ref"),
        "host": run.get("host"),
        "pool": run.get("pool"),
        "branch": run.get("branch"),
        "worktree": run.get("worktree"),
        "session_id": run.get("session_id"),
        "wait_reason": run.get("wait_reason"),
        "error_code": run.get("error_code"),
        "updated_at": run.get("updated_at"),
        "open": list(run.get("open") or []),
    }


def _pool_health(pool: dict) -> str:
    if not pool.get("enabled"):
        return "disabled"
    cb = pool.get("circuit_breaker")
    if isinstance(cb, dict) and cb.get("open"):
        return "circuit_open"
    if isinstance(cb, str) and cb in ("open", "tripped"):
        return "circuit_open"
    if pool.get("stale"):
        return "stale"
    return "healthy"


def _read_evolve(state_root: Path, warnings: list[str]) -> list[dict]:
    """Read `<state-root>/evolve/brief.json` (+ `results.tsv` fallback) without hard coupling."""
    evolve_dir = state_root / "evolve"
    brief_path = evolve_dir / "brief.json"
    results_path = evolve_dir / "results.tsv"
    upgrades: list[dict] = []
    seen_ids: set[str] = set()

    def add_entry(raw: Any, default_status: str | None = None, default_auto: bool = False) -> None:
        if not isinstance(raw, dict):
            return
        uid = str(raw.get("id") or raw.get("proposal_id") or raw.get("run_id") or f"up-{len(upgrades) + 1}")
        if uid in seen_ids:
            return
        seen_ids.add(uid)
        status = str(raw.get("status") or raw.get("state") or default_status or "pending")
        is_auto = bool(raw.get("auto_applied")) if "auto_applied" in raw else (
            True if status == "auto_applied" else default_auto
        )
        entry = {
            "id": uid,
            "title": raw.get("title") or raw.get("summary") or raw.get("description") or uid,
            "status": status,
            "auto_applied": is_auto,
            "bench": raw.get("bench") or raw.get("scorecard"),
            "risk_tier": raw.get("risk_tier") or raw.get("tier"),
            "changed_files": raw.get("changed_files"),
            "safety_paths": raw.get("safety_paths"),
            "evidence_summary": raw.get("evidence_summary"),
            "rollback_ref": raw.get("rollback_ref"),
            "created_at": raw.get("created_at") or raw.get("at"),
            "applied_at": raw.get("applied_at"),
            "commit": raw.get("commit") or raw.get("sha"),
            "reason": raw.get("reason"),
        }
        upgrades.append(entry)

    if brief_path.is_file():
        try:
            data = json.loads(brief_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                for item in data:
                    add_entry(item)
            elif isinstance(data, dict):
                for key in ("pending", "proposals"):
                    for item in data.get(key) or []:
                        add_entry(item, default_status="pending", default_auto=False)
                for key in ("recent", "applied", "history"):
                    for item in data.get(key) or []:
                        add_entry(item, default_status="applied", default_auto=False)
                for key in ("upgrades", "items"):
                    for item in data.get(key) or []:
                        add_entry(item)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"evolve/brief.json: {type(exc).__name__}: {exc}")

    if not upgrades and results_path.is_file():
        try:
            with results_path.open("r", encoding="utf-8", newline="") as fh:
                reader = csv.DictReader(fh, delimiter="\t")
                rows = list(reader)
            for idx, row in enumerate(rows[-10:], start=1):
                add_entry(
                    {
                        "id": row.get("id") or row.get("proposal_id") or f"tsv-{idx}",
                        "title": row.get("title") or row.get("description") or row.get("target") or f"Upgrade {idx}",
                        "status": row.get("status") or "applied",
                        "auto_applied": str(row.get("auto_applied") or "").lower() in ("1", "true", "yes"),
                        "created_at": row.get("timestamp") or row.get("at"),
                        "commit": row.get("commit") or row.get("sha"),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"evolve/results.tsv: {type(exc).__name__}: {exc}")

    return upgrades


def _build_needs_and_notices(
    hitl_items: list[dict],
    session_issues: list[dict],
    runs_by_id: dict[str, dict],
) -> tuple[list[dict], list[dict]]:
    needs_me: list[dict] = []
    notices: list[dict] = []
    represented_refs: set[str] = set()

    for h in hitl_items:
        origin = h.get("origin") or {}
        if _is_notice(h):
            notices.append(
                {
                    "id": h["id"],
                    "hitl_type": h.get("hitl_type"),
                    "title": h.get("title"),
                    "urgency": h.get("urgency") or "normal",
                    "origin": origin,
                    "created_at": h.get("created_at"),
                }
            )
            continue
        run = runs_by_id.get(origin.get("run_id") or "")
        if origin.get("ref"):
            represented_refs.add(str(origin["ref"]))
        needs_me.append(
            {
                "kind": "hitl",
                "id": h["id"],
                "hitl_type": h.get("hitl_type"),
                "title": h.get("title"),
                "urgency": h.get("urgency") or "normal",
                "deadline": h.get("deadline"),
                "choices": list(h.get("choices") or []),
                "recommended": h.get("recommended"),
                "origin": origin,
                "outcome": h.get("outcome"),
                "gate": h.get("gate"),
                "created_at": h.get("created_at"),
                "open": list((run or {}).get("open") or []),
            }
        )

    for issue in session_issues:
        gate = issue.get("gate")
        ref = issue.get("ref")
        if not gate or gate == "user_pause" or issue.get("paused") or not ref or ref in represented_refs:
            continue
        needs_me.append(
            {
                "kind": "issue_gate",
                "id": ref,
                "ref": ref,
                "title": issue.get("title"),
                "gate": gate,
                "urgency": "blocking",
                "deadline": None,
                "stage": issue.get("stage"),
                "remaining_ac": list(issue.get("remaining") or []),
                "pending_checks": dict(issue.get("pending") or {}),
                "created_at": issue.get("updated_at"),
            }
        )

    needs_me.sort(
        key=lambda item: (
            URGENCY_ORDER.get(item.get("urgency"), 9),
            0 if item.get("kind") == "hitl" else 1,
            0 if item.get("deadline") else 1,
            item.get("deadline") or "",
            item.get("created_at") or "",
        )
    )
    notices.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return needs_me, notices


def _build_issues(
    session_issues: list[dict],
    iterations: list[dict],
    all_runs: list[dict],
    intake_open: list[dict],
    needs_me: list[dict],
    *,
    intake_extra: list[dict] | None = None,
    worktrees: list[dict] | None = None,
) -> list[dict]:
    intake_by_ref: dict[str, dict] = {}
    for i in [*(intake_open or ()), *(intake_extra or ())]:
        if not isinstance(i, dict):
            continue
        for key in (i.get("id"), i.get("alias"), i.get("number"), i.get("full_number")):
            if key:
                intake_by_ref[str(key)] = i

    iter_by_ref: dict[str, dict] = {}
    for it in iterations:
        for key in (it.get("alias"), it.get("number"), it.get("full_number"), it.get("id")):
            if key:
                iter_by_ref[str(key)] = it

    hitl_by_ref: dict[str, list[str]] = {}
    hitl_by_run: dict[str, list[str]] = {}
    for h in needs_me:
        if h.get("kind") != "hitl":
            continue
        origin = h.get("origin") or {}
        if origin.get("ref"):
            hitl_by_ref.setdefault(str(origin["ref"]), []).append(h["id"])
        if origin.get("run_id"):
            hitl_by_run.setdefault(str(origin["run_id"]), []).append(h["id"])

    active_runs = [r for r in all_runs if r.get("status") in ACTIVE_RUN_STATUSES]
    runs_by_intake: dict[str, list[dict]] = {}
    for r in active_runs:
        key = str(r.get("intake_ref") or r.get("run_id") or "")
        runs_by_intake.setdefault(key, []).append(_run_summary(r))

    entries: dict[str, dict] = {}
    entry_aliases: dict[str, dict] = {}

    for row in session_issues:
        ref = str(row["ref"])
        stage = "paused" if row.get("paused") else (row.get("gate") or row.get("stage") or "active")
        entry = {
            "ref": ref,
            "title": row.get("title") or ref,
            "stage": stage,
            "gate": row.get("gate"),
            "paused": bool(row.get("paused")),
            "remaining_ac": list(row.get("remaining") or []),
            "pending_checks": dict(row.get("pending") or {}),
            "runs": [],
            "blocking_hitl_ids": list(hitl_by_ref.get(ref, [])),
        }
        entries[ref] = entry
        entry_aliases[ref] = entry

    for it in iterations:
        ref = str(it.get("alias") or it.get("number") or it.get("id"))
        if ref in entries:
            entry = entries[ref]
        else:
            entry = {
                "ref": ref,
                "title": it.get("title") or ref,
                "stage": it.get("phase") or it.get("status") or "active",
                "gate": None,
                "paused": False,
                "remaining_ac": [],
                "pending_checks": {},
                "runs": [],
                "blocking_hitl_ids": list(hitl_by_ref.get(ref, [])),
            }
            entries[ref] = entry
        for key in (it.get("alias"), it.get("number"), it.get("full_number"), it.get("id")):
            if key:
                entry_aliases.setdefault(str(key), entry)

    def _resolve_target_entry(key: str, intake_item: dict) -> dict | None:
        if key in entry_aliases:
            return entry_aliases[key]
        for wi in intake_item.get("work_items") or []:
            wkey = wi.get("id") or wi.get("ref") or wi.get("number") or wi.get("alias") if isinstance(wi, dict) else wi
            if not wkey:
                continue
            if str(wkey) in entry_aliases:
                return entry_aliases[str(wkey)]
            it = iter_by_ref.get(str(wkey))
            if it:
                iref = str(it.get("alias") or it.get("number") or it.get("id"))
                if iref in entries:
                    return entries[iref]
        for cand in (intake_item.get("number"), intake_item.get("alias"), intake_item.get("id")):
            if cand and str(cand) in entry_aliases:
                return entry_aliases[str(cand)]
        return None

    for intake_key, run_list in runs_by_intake.items():
        intake_item = intake_by_ref.get(intake_key) or {}
        target_ref = str(intake_item.get("alias") or intake_item.get("number") or intake_key)
        matched = _resolve_target_entry(intake_key, intake_item)
        if matched is None:
            first_status = run_list[0].get("status") or "active"
            matched = {
                "ref": target_ref,
                "title": intake_item.get("title") or run_list[0].get("branch") or target_ref,
                "stage": first_status,
                "gate": None,
                "paused": False,
                "remaining_ac": [],
                "pending_checks": {},
                "runs": [],
                "blocking_hitl_ids": list(hitl_by_ref.get(target_ref, [])),
            }
            entries[target_ref] = matched
            entry_aliases[target_ref] = matched
        matched["runs"].extend(run_list)
        for r in run_list:
            for hid in hitl_by_run.get(str(r.get("run_id") or ""), []):
                if hid not in matched["blocking_hitl_ids"]:
                    matched["blocking_hitl_ids"].append(hid)

    # Surface adopted external worktrees alongside autopilot runs.
    seen_wt_paths = {r.get("worktree") for e in entries.values() for r in e["runs"] if r.get("worktree")}
    for wt in worktrees or ():
        if not isinstance(wt, dict) or wt.get("source") != "adopt":
            continue
        if wt.get("path") in seen_wt_paths:
            continue
        ref = str(wt.get("iteration_ref") or wt.get("issue_ref") or wt.get("intake_ref") or wt.get("path") or "")
        if not ref:
            continue
        intake_item = intake_by_ref.get(str(wt.get("intake_ref") or ref)) or {}
        matched = _resolve_target_entry(ref, intake_item)
        if matched is None:
            matched = {
                "ref": ref,
                "title": wt.get("title") or wt.get("branch") or ref,
                "stage": "adopted",
                "gate": None,
                "paused": False,
                "remaining_ac": [],
                "pending_checks": {},
                "runs": [],
                "blocking_hitl_ids": list(hitl_by_ref.get(ref, [])),
            }
            entries[ref] = matched
            entry_aliases[ref] = matched
        matched["runs"].append({
            "run_id": wt.get("run_id") or f"wt:{wt.get('branch') or Path(str(wt.get('path'))).name}",
            "kind": "adopted",
            "status": "adopted",
            "intake_ref": wt.get("intake_ref"),
            "host": wt.get("host"),
            "pool": None,
            "branch": wt.get("branch"),
            "worktree": wt.get("path"),
            "session_id": wt.get("session_id"),
            "wait_reason": None,
            "error_code": None,
            "updated_at": wt.get("bound_at"),
            "open": [],
        })

    return list(entries.values())


def from_snapshot(
    snap: dict,
    state_root: Path | str,
    *,
    warnings: list[str] | None = None,
    adapters_root: Path | None = None,
) -> dict:
    """Project a `landscape.snapshot` dict into the unified dashboard view-model."""
    sr = Path(state_root)
    warn_list = list(warnings if warnings is not None else (snap.get("warnings") or []))
    linked = landscape.with_open_links(snap, warn_list, adapters_root)

    runs_map = linked.get("runs") or {}
    all_runs = [r for rows in runs_map.values() for r in rows]
    runs_by_id = {str(r["run_id"]): r for r in all_runs if r.get("run_id")}

    hitl_items = linked.get("hitl") or []
    snap_notices = linked.get("notices") or []
    session_issues = linked.get("session_issues") or []
    iterations = linked.get("iterations") or []
    intake_section = linked.get("intake") or {}
    intake_open = intake_section.get("open") or []
    intake_referenced = intake_section.get("referenced") or []
    worktrees = linked.get("worktrees") or []

    needs_me, notices = _build_needs_and_notices(hitl_items, session_issues, runs_by_id)
    seen_notices = {n["id"] for n in notices}
    for n in snap_notices:
        if isinstance(n, dict) and n.get("id") and n["id"] not in seen_notices:
            seen_notices.add(n["id"])
            notices.append(
                {
                    "id": n["id"],
                    "hitl_type": n.get("hitl_type"),
                    "title": n.get("title"),
                    "urgency": n.get("urgency") or "normal",
                    "origin": n.get("origin") or {},
                    "created_at": n.get("created_at"),
                }
            )
    notices.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    issues = _build_issues(
        session_issues,
        iterations,
        all_runs,
        intake_open,
        needs_me,
        intake_extra=intake_referenced,
        worktrees=worktrees,
    )
    ready_branches = [
        _run_summary(r)
        for r in sorted(runs_map.get("ready") or [], key=lambda x: x.get("updated_at") or "", reverse=True)
    ]
    upgrades = _read_evolve(sr, warn_list)
    archive = list(linked.get("archive") or [])
    callbacks_pending = linked.get("callbacks_pending") or {"drafts": [], "relay": []}
    if not isinstance(callbacks_pending, dict):
        callbacks_pending = {"drafts": [], "relay": []}
    cb_drafts = list(callbacks_pending.get("drafts") or [])
    cb_relay = list(callbacks_pending.get("relay") or [])

    quota = linked.get("quota") or {}
    pools_out: dict[str, dict] = {}
    for name, p in (quota.get("pools") or {}).items():
        pools_out[name] = {
            "host": p.get("host"),
            "enabled": bool(p.get("enabled")),
            "stale": bool(p.get("stale")),
            "pace_surplus": p.get("pace_surplus"),
            "health": _pool_health(p),
            "circuit_breaker": p.get("circuit_breaker"),
            "buckets": list(p.get("buckets") or []),
        }

    admission = linked.get("admission") or {"admit": False, "reasons": []}
    slots = linked.get("slots") or {}
    running_agents = len(runs_map.get("running") or [])
    pending_upgrades = sum(1 for u in upgrades if u.get("status") == "pending")

    return {
        "generated_at": linked.get("generated_at"),
        "enabled": bool(linked.get("enabled")),
        "fleet": {
            "admission": {
                "admit": bool(admission.get("admit")),
                "reasons": list(admission.get("reasons") or []),
            },
            "slots": slots,
            "pools": pools_out,
            "quota_stale": bool(quota.get("stale")),
            "snapshot_at": quota.get("snapshot_at"),
            "counts": {
                "blocking_hitl": len(needs_me),
                "notices": len(notices),
                "active_issues": len(issues),
                "running_agents": running_agents,
                "ready_branches": len(ready_branches),
                "pending_upgrades": pending_upgrades,
                "archive": len(archive),
                "pending_callbacks": len(cb_drafts) + len(cb_relay),
            },
        },
        "needs_me": needs_me,
        "notices": notices,
        "issues": issues,
        "ready_branches": ready_branches,
        "worktrees": list(worktrees),
        "branch_sync": linked.get("branch_sync"),
        "upgrades": upgrades,
        "archive": archive,
        "callbacks_pending": {"drafts": cb_drafts, "relay": cb_relay},
        "warnings": warn_list,
    }


def build(
    state_root: Path | str,
    *,
    db: Any = None,
    project: str | None = None,
    lease_dir: Path | None = None,
    reader: Any = None,
    full: bool = False,
    adapters_root: Path | None = None,
) -> dict:
    """Read-only snapshot + projection into the unified dashboard view-model."""
    snap = landscape.snapshot(
        state_root,
        db=db,
        project=project,
        lease_dir=lease_dir,
        reader=reader,
        full=full,
    )
    return from_snapshot(snap, state_root, adapters_root=adapters_root)
