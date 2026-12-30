"""Unified workbench dashboard view-model (`delivery.py status --view dashboard`).

Projects the read-only landscape snapshot (autopilot, runs, HITL, stops, work items, quota)
plus optional `<state-root>/evolve/brief.json` and `results.tsv` into an actionability-first JSON
view-model for the local web UI and external workbench clients. Python standard library only; no tool names.
"""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from typing import Any

import landscape

URGENCY_ORDER = {"blocking": 0, "normal": 1}
ACTIVE_RUN_STATUSES = ("queued", "running", "waiting", "ready", "manual", "failed")
VALID_ADMISSION_STATES = ("ok", "busy", "throttled", "paused")


def _compact_top_processes(admission: dict, limit: int = 3) -> list[dict[str, Any]]:
    """Extract up to `limit` compact process attributions from admission or readings."""
    raw = admission.get("top_processes")
    if not isinstance(raw, list):
        readings = admission.get("readings")
        raw = readings.get("top_processes") if isinstance(readings, dict) else None
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if len(out) >= limit:
            break
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        entry: dict[str, Any] = {"name": name.strip()}
        cpu = item.get("cpu_pct")
        if isinstance(cpu, (int, float)) and not isinstance(cpu, bool) and math.isfinite(cpu):
            entry["cpu_pct"] = round(float(cpu), 1)
        out.append(entry)
    return out


def _derive_admission_state(
    admission: dict,
    slots: dict,
    budget: Any,
    active_maintenance: Any,
    active_self_applies: Any,
) -> str:
    """Return the 4-state admission status: ok | busy | throttled | paused."""
    explicit = admission.get("state")
    if isinstance(explicit, str) and explicit in VALID_ADMISSION_STATES:
        return explicit
    if not admission.get("admit") or admission.get("level") == "paused":
        return "paused"
    throttle_reasons = admission.get("throttle_reasons")
    if admission.get("level") == "throttled" or (isinstance(throttle_reasons, list) and len(throttle_reasons) > 0):
        return "throttled"
    if isinstance(budget, dict) and budget.get("busy") is True:
        return "busy"
    has_maint = bool(active_maintenance) or bool(active_self_applies)
    bg = slots.get("background") if isinstance(slots, dict) else None
    if has_maint and isinstance(bg, dict):
        used, limit = bg.get("used"), bg.get("limit")
        if (
            isinstance(used, (int, float)) and not isinstance(used, bool)
            and isinstance(limit, (int, float)) and not isinstance(limit, bool)
            and used >= limit
        ):
            return "busy"
    return "ok"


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
        "work_item_ref": run.get("work_item_ref"),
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
    session_work_items: list[dict],
    runs_by_id: dict[str, dict],
    wi_by_ref: dict[str, dict] | None = None,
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
                    "body": h.get("body"),
                    "urgency": h.get("urgency") or "normal",
                    "origin": origin,
                    "payload": h.get("payload"),
                    "created_at": h.get("created_at"),
                }
            )
            continue
        run = runs_by_id.get(origin.get("run_id") or "")
        if origin.get("ref"):
            represented_refs.add(str(origin["ref"]))
        entry: dict[str, Any] = {
            "kind": "hitl",
            "id": h["id"],
            "hitl_type": h.get("hitl_type"),
            "title": h.get("title"),
            "body": h.get("body"),
            "urgency": h.get("urgency") or "normal",
            "deadline": h.get("deadline"),
            "choices": list(h.get("choices") or []),
            "recommended": h.get("recommended"),
            "origin": origin,
            "outcome": h.get("outcome"),
            "payload": h.get("payload"),
            "gate": h.get("gate"),
            "hard_gate": bool(h.get("hard_gate")),
            "quick_replies": list(h.get("quick_replies") or []),
            "admission_class": h.get("admission_class"),
            "questions": list(h.get("questions") or []),
            "binding": h.get("binding"),
            "created_at": h.get("created_at"),
            "updated_at": h.get("updated_at"),
            "open": list((run or {}).get("open") or []),
        }
        if origin.get("run_id"):
            raw_wi_ref = (run or {}).get("work_item_ref") or origin.get("ref")
            wi_item = (wi_by_ref or {}).get(str(raw_wi_ref)) if raw_wi_ref else None
            entry["work_item_ref"] = (
                (wi_item.get("number") or wi_item.get("alias") or wi_item.get("id"))
                if wi_item
                else raw_wi_ref
            )
            entry["work_item_title"] = (
                (wi_item.get("title") if wi_item else None)
                or (run or {}).get("task_title")
                or (run or {}).get("work_item_title")
            )
            entry["branch"] = (run or {}).get("branch")
        needs_me.append(entry)

    for issue in session_work_items:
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
    session_work_items: list[dict],
    all_runs: list[dict],
    work_items_open: list[dict],
    needs_me: list[dict],
    *,
    work_items_extra: list[dict] | None = None,
    worktrees: list[dict] | None = None,
) -> list[dict]:
    wi_by_ref: dict[str, dict] = {}
    for i in [*(work_items_open or ()), *(work_items_extra or ())]:
        if not isinstance(i, dict):
            continue
        for key in (i.get("id"), i.get("alias"), i.get("number"), i.get("full_number")):
            if key:
                wi_by_ref[str(key)] = i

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
    runs_by_wi: dict[str, list[dict]] = {}
    for r in active_runs:
        key = str(r.get("work_item_ref") or r.get("run_id") or "")
        runs_by_wi.setdefault(key, []).append(_run_summary(r))

    entries: dict[str, dict] = {}
    entry_aliases: dict[str, dict] = {}

    for row in session_work_items:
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

    for wi in work_items_open or ():
        if not isinstance(wi, dict):
            continue
        if wi.get("status") not in ("ready", "in_progress", "verifying"):
            continue
        ref = str(wi.get("alias") or wi.get("number") or wi.get("id") or "")
        if not ref:
            continue
        if ref in entries:
            entry = entries[ref]
        else:
            entry = {
                "ref": ref,
                "title": wi.get("title") or ref,
                "stage": wi.get("phase") or wi.get("status") or "active",
                "gate": None,
                "paused": False,
                "remaining_ac": [],
                "pending_checks": {},
                "runs": [],
                "blocking_hitl_ids": list(hitl_by_ref.get(ref, [])),
            }
            entries[ref] = entry
        for key in (wi.get("alias"), wi.get("number"), wi.get("full_number"), wi.get("id")):
            if key:
                entry_aliases.setdefault(str(key), entry)

    def _resolve_target_entry(key: str, wi_item: dict) -> dict | None:
        if key in entry_aliases:
            return entry_aliases[key]
        for cand in (wi_item.get("number"), wi_item.get("alias"), wi_item.get("id")):
            if cand and str(cand) in entry_aliases:
                return entry_aliases[str(cand)]
        return None

    for wi_key, run_list in runs_by_wi.items():
        wi_item = wi_by_ref.get(wi_key) or {}
        target_ref = str(wi_item.get("alias") or wi_item.get("number") or wi_key)
        matched = _resolve_target_entry(wi_key, wi_item)
        if matched is None:
            first_status = run_list[0].get("status") or "active"
            matched = {
                "ref": target_ref,
                "title": wi_item.get("title") or run_list[0].get("branch") or target_ref,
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
        ref = str(wt.get("work_item_ref") or wt.get("path") or "")
        if not ref:
            continue
        wi_item = wi_by_ref.get(ref) or {}
        matched = _resolve_target_entry(ref, wi_item)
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
            "work_item_ref": wt.get("work_item_ref"),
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
    ops_recovery = list(linked.get("ops_recovery") or [])
    session_work_items = linked.get("session_work_items") or []
    wi_section = linked.get("work_items") or {}
    wi_open = wi_section.get("open") or []
    wi_referenced = wi_section.get("referenced") or []
    worktrees = linked.get("worktrees") or []

    wi_by_ref: dict[str, dict] = {}
    for wi in [*(wi_referenced or ()), *(wi_open or ())]:
        if not isinstance(wi, dict):
            continue
        for key in (wi.get("id"), wi.get("alias"), wi.get("number"), wi.get("full_number")):
            if key:
                wi_by_ref[str(key)] = wi

    needs_me, notices = _build_needs_and_notices(
        hitl_items, session_work_items, runs_by_id, wi_by_ref=wi_by_ref
    )
    seen_notices = {n["id"] for n in notices}
    for n in snap_notices:
        if isinstance(n, dict) and n.get("id") and n["id"] not in seen_notices:
            seen_notices.add(n["id"])
            notices.append(
                {
                    "id": n["id"],
                    "hitl_type": n.get("hitl_type"),
                    "title": n.get("title"),
                    "body": n.get("body"),
                    "payload": n.get("payload"),
                    "urgency": n.get("urgency") or "normal",
                    "origin": n.get("origin") or {},
                    "created_at": n.get("created_at"),
                }
            )
    notices.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    issues = _build_issues(
        session_work_items,
        all_runs,
        wi_open,
        needs_me,
        work_items_extra=wi_referenced,
        worktrees=worktrees,
    )
    ready_branches = [
        _run_summary(r)
        for r in sorted(runs_map.get("ready") or [], key=lambda x: x.get("updated_at") or "", reverse=True)
    ]
    upgrades = _read_evolve(sr, warn_list)
    archive = list(linked.get("archive") or [])
    external_waits_all = [w for w in (linked.get("external_waits") or []) if isinstance(w, dict)]
    waiting_external = [
        {
            "wait_id": w.get("wait_id"),
            "owner_kind": w.get("owner_kind"),
            "owner_id": w.get("owner_id"),
            "run_id": w.get("run_id"),
            "work_item_ref": w.get("work_item_ref"),
            "group_id": w.get("group_id"),
            "fan_in_mode": w.get("fan_in_mode"),
            "status": w.get("status"),
            "channel": w.get("channel"),
            "target_ref": w.get("target_ref"),
            "correlation_token": w.get("correlation_token"),
            "nudge_at": w.get("nudge_at"),
            "nudge_sent_at": w.get("nudge_sent_at"),
            "deadline_at": w.get("deadline_at"),
            "deadline_action": w.get("deadline_action"),
            "created_at": w.get("created_at"),
            "updated_at": w.get("updated_at"),
        }
        for w in external_waits_all
        if w.get("status") in ("pending", "escalated")
    ]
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
    budget = admission.get("budget") if isinstance(admission.get("budget"), dict) else linked.get("budget")
    adm_state = _derive_admission_state(
        admission,
        slots,
        budget,
        linked.get("active_maintenance"),
        linked.get("active_self_applies"),
    )
    adm_level = admission.get("level") or (
        "paused" if adm_state == "paused" else ("throttled" if adm_state == "throttled" else "ok")
    )
    top_procs = _compact_top_processes(admission)
    admission_out: dict[str, Any] = {
        "admit": bool(admission.get("admit")),
        "state": adm_state,
        "level": adm_level,
        "reasons": list(admission.get("reasons") or []),
        "throttle_reasons": list(admission.get("throttle_reasons") or []),
        "max_background_slots": admission.get("max_background_slots"),
    }
    if isinstance(budget, dict):
        admission_out["budget"] = dict(budget)
    if top_procs:
        admission_out["top_processes"] = top_procs
    running_agents = len(runs_map.get("running") or [])
    pending_upgrades = sum(1 for u in upgrades if u.get("status") == "pending")

    return {
        "generated_at": linked.get("generated_at"),
        "enabled": bool(linked.get("enabled")),
        "fleet": {
            "admission": admission_out,
            "slots": slots,
            "pools": pools_out,
            "quota_stale": bool(quota.get("stale")),
            "snapshot_at": quota.get("snapshot_at"),
            "counts": {
                "blocking_hitl": len(needs_me),
                "notices": len(notices),
                "ops_recovery": len(ops_recovery),
                "active_issues": len(issues),
                "running_agents": running_agents,
                "ready_branches": len(ready_branches),
                "pending_upgrades": pending_upgrades,
                "archive": len(archive),
                "pending_callbacks": len(cb_drafts) + len(cb_relay),
                "waiting_external": len(waiting_external),
            },
        },
        "needs_me": needs_me,
        "h4_groups": list(linked.get("h4_groups") or []),
        "notices": notices,
        "ops_recovery": ops_recovery,
        "issues": issues,
        "ready_branches": ready_branches,
        "waiting_external": waiting_external,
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
