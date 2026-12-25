"""Structural triage, clustering, and low-priority auto-promotion for `bucket=telemetry`.

Implements D-aab02927 / WI-14019d7b without any idle-time or nighttime scheduling concept:
1. Auto-archives noise/obsolete telemetry items (`fixed_in`, exclusively disabled hosts, or stale).
2. Clusters remaining open telemetry items by structural protocol fields (`kind`, `component`, repo).
3. Groups `proposal_kinds` (permission / policy boundary signals) into a single deduplicated HITL
   proposal item for the owner instead of auto-executing them.
4. Promotes actionable `loome` clusters as a single `improvement` work item at low priority
   (`P3` by default, strictly below business `P0..P2`) with `auto_start=True`, then archives
   the clustered member telemetry items so similar issues are handled together by autopilot's
   existing queue, tests, independent review, and `self-apply` loop.

Standard library only; no natural-language keyword lists.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.handoff import hitl
from core.workflow import autopilot_config
from data import label
import work_items as work_items_mod

DEFAULT_CONFIG: dict[str, Any] = copy.deepcopy(autopilot_config.DEFAULTS["telemetry_triage"])
DEFAULT_INTERVAL_S = int(DEFAULT_CONFIG["interval_s"])

CLUSTER_REF_PREFIX = "telemetry-cluster:"
ACTIVE_CLUSTER_STATES = frozenset({"ready", "in_progress", "verifying"})
OWNER_HELD_CLUSTER_STATES = frozenset({"intake", "needs_info", "deferred"})
OPEN_CLUSTER_STATES = ACTIVE_CLUSTER_STATES | OWNER_HELD_CLUSTER_STATES
_WAVE_SUFFIX_RE = re.compile(r":w(\d+)$")
_AUTOPILOT_TOP_KEYS = (
    frozenset(autopilot_config.DEFAULTS.keys())
    - frozenset(autopilot_config.DEFAULTS["telemetry_triage"].keys())
    - {"telemetry_triage"}
)

# Canonical protocol-syntax headers emitted by `feedback.py` (never free-text intent matching).
_TITLE_KIND_RE = re.compile(r"^\[([A-Za-z0-9_.:-]+)\]\s*(.*)$")
_COMPONENT_RE = re.compile(r"^([A-Za-z0-9_.-]+)(?:\s*:|\s+|$)")
_HOSTS_RE = re.compile(r"\(hosts:\s*([^)]*)\)")
_EVENTS_RE = re.compile(r":\s*(\d+)\s+events?\b")


def effective_config(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge user/autopilot `telemetry_triage` settings with defaults."""
    cfg = copy.deepcopy(autopilot_config.DEFAULTS["telemetry_triage"])
    if isinstance(raw, dict):
        if "telemetry_triage" in raw:
            src = raw["telemetry_triage"] if isinstance(raw["telemetry_triage"], dict) else {}
        elif any(k in _AUTOPILOT_TOP_KEYS for k in raw):
            src = {}
        else:
            src = raw
        for key in cfg:
            if key in src and src[key] is not None:
                cfg[key] = copy.deepcopy(src[key])
    return cfg


def parse_signal_header(item: dict[str, Any]) -> dict[str, Any]:
    """Extract canonical structural metadata emitted by `feedback.py` from a telemetry item."""
    title = str(item.get("title") or "").strip()
    summary = str(item.get("summary") or "").strip()

    kind = "unknown"
    component = "general"
    m_title = _TITLE_KIND_RE.match(title)
    if m_title:
        kind = m_title.group(1).strip().lower() or "unknown"
        rest = m_title.group(2).strip()
        m_comp = _COMPONENT_RE.match(rest)
        if m_comp:
            component = m_comp.group(1).strip().lower() or "general"

    hosts: list[str] = []
    m_hosts = _HOSTS_RE.search(summary)
    if m_hosts:
        for raw_h in m_hosts.group(1).split(","):
            h = raw_h.strip().lower()
            if h and h != "unknown" and h not in hosts:
                hosts.append(h)

    event_count = 1
    m_events = _EVENTS_RE.search(summary)
    if m_events:
        try:
            event_count = max(1, int(m_events.group(1)))
        except ValueError:
            event_count = 1

    return {
        "kind": kind,
        "component": component,
        "hosts": hosts,
        "event_count": event_count,
    }


def classify_archive_reason(item: dict[str, Any], *, disabled_hosts: set[str]) -> str | None:
    """Return a deterministic archive reason if a telemetry item is fixed or obsolete."""
    fixed_in = item.get("fixed_in")
    if isinstance(fixed_in, str) and fixed_in.strip():
        return f"already fixed in {fixed_in.strip()}"
    meta = parse_signal_header(item)
    if disabled_hosts and meta["hosts"] and all(h in disabled_hosts for h in meta["hosts"]):
        hosts_str = ", ".join(meta["hosts"])
        return f"disabled host only: {hosts_str}"
    return None


def cluster_key_for(item: dict[str, Any], *, auto_promote_repos: list[str]) -> tuple[str, str, str, str]:
    """Compute `(cluster_key, kind, component, target_repo)` using structural fields only."""
    meta = parse_signal_header(item)
    repos = [str(r).strip() for r in (item.get("repos") or []) if isinstance(r, str) and str(r).strip()]
    promote_set = {r.strip() for r in auto_promote_repos if isinstance(r, str) and r.strip()}
    matched_promote = [r for r in repos if r in promote_set]
    if matched_promote:
        target_repo = sorted(matched_promote)[0]
    elif repos:
        target_repo = "+".join(sorted(dict.fromkeys(repos)))
    else:
        target_repo = "unscoped"
    key = f"{meta['kind']}:{meta['component']}:{target_repo}"
    return key, meta["kind"], meta["component"], target_repo


def cluster_ref(cluster_key: str) -> str:
    """Stable `work_item.ref` for one telemetry cluster."""
    digest = hashlib.sha256(cluster_key.encode("utf-8")).hexdigest()[:12]
    return f"{CLUSTER_REF_PREFIX}{digest}"


def _item_ref_label(item: dict[str, Any]) -> str:
    return label(work_items_mod.ident(item))


def _format_cluster_summary(
    cluster_key: str,
    members: list[dict[str, Any]],
    total_events: int,
    *,
    is_proposal: bool = False,
) -> str:
    mode = "policy/permission proposal" if is_proposal else "auto-fix cluster"
    header = (
        f"Telemetry {mode} `{cluster_key}`: {len(members)} signal(s), {total_events} total event(s)."
    )
    lines = [header, "", "Members:"]
    for item in members[:15]:
        ref = _item_ref_label(item)
        sig_ref = item.get("ref") or ""
        title = str(item.get("title") or "").strip()[:120]
        lines.append(f"- {ref} ({sig_ref}): {title}")
    if len(members) > 15:
        lines.append(f"- ... and {len(members) - 15} more signal(s)")
    if not is_proposal:
        lines.append("")
        lines.append("Fix the shared root cause across this cluster in one branch, with unit tests.")
    return "\n".join(lines)


def _base_cluster_ref(iref: str) -> str:
    if not iref.startswith(CLUSTER_REF_PREFIX):
        return iref
    return _WAVE_SUFFIX_RE.sub("", iref)


def _next_wave_ref(base_ref: str, existing_refs: set[str]) -> str:
    if base_ref not in existing_refs:
        return base_ref
    wave = 2
    while f"{base_ref}:w{wave}" in existing_refs:
        wave += 1
    return f"{base_ref}:w{wave}"


def _parse_iso_dt(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _member_arrival_dt(item: dict[str, Any]) -> dt.datetime | None:
    candidates = [item.get("updated_at"), item.get("received_at"), item.get("created_at")]
    for entry in item.get("seen") or []:
        if isinstance(entry, dict) and entry.get("at"):
            candidates.append(entry["at"])
    parsed = [t for t in (_parse_iso_dt(c) for c in candidates) if t is not None]
    return max(parsed) if parsed else None


def _closed_cluster_dt(item: dict[str, Any]) -> dt.datetime | None:
    parsed = [
        t for t in (
            _parse_iso_dt(item.get(k))
            for k in ("done_at", "decided_at", "archived_at", "released_at", "updated_at")
        )
        if t is not None
    ]
    return max(parsed) if parsed else None


def empty_result(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return a clean no-op triage result (e.g. when no project config exists yet)."""
    cfg = effective_config(config)
    return {
        "dry_run": False,
        "priority": cfg["priority"],
        "counts": {
            "scanned": 0,
            "archived": 0,
            "clusters": 0,
            "promoted": 0,
            "proposals": 0,
            "deferred": 0,
        },
        "archived": [],
        "promoted": [],
        "proposals": [],
        "deferred": [],
        "clusters": [],
    }


def _create_and_accept_cluster_item(
    q: work_items_mod.WorkItems,
    *,
    cref: str,
    title: str,
    summary: str,
    repos: list[str],
    priority: str,
    by: str,
    reason: str,
    members: list[dict[str, Any]],
    now_dt: dt.datetime | None = None,
) -> tuple[str, str, list[str]]:
    """Create a cluster work item, accept it with `auto_start=True`, and archive members if active."""
    add_res = q.add(SimpleNamespace(
        source="other",
        ref=cref,
        title=title,
        summary=summary,
        bucket="work",
        type="improvement",
        kind="improvement",
        repo=repos,
        priority=priority,
        requester=by,
        assignee=None,
        link=[],
        received_at=None,
        due=None,
        trigger=None,
        by=by,
        status="intake",
        visibility="private",
        parent=None,
        channel_origin=None,
        callback=[],
        input_id=None,
        subject_version=None,
        derived_from=[],
        depends_on=[],
        blocks_release=[],
        warns_release=[],
        pre_release=[],
        pre_release_mode=None,
    ))
    promoted_id = add_res["id"]
    current_status = add_res.get("status")
    if current_status in work_items_mod.DECIDABLE:
        dec_res = q.decide(SimpleNamespace(
            id=promoted_id,
            decision="accept",
            by=by,
            priority=priority,
            reason=reason,
            duplicate_of=None,
            auto_start=True,
            due=None,
            revisit_at=None,
            trigger=None,
            clear_trigger=False,
            waiting_on=None,
            repro=None,
            fixed_in=None,
            queue_repro=False,
        ))
        current_status = dec_res.get("status", current_status)
    archived_ids: list[str] = []
    if current_status in ACTIVE_CLUSTER_STATES:
        for m in members:
            if m["_id"] == promoted_id:
                continue
            q.archive(
                m["_id"],
                by=by,
                reason=f"clustered into {cref}",
                now_dt=now_dt,
            )
            archived_ids.append(m["_id"])
    return promoted_id, str(current_status or ""), archived_ids


def validate_proposal_origin(origin: dict[str, Any]) -> tuple[str, str]:
    """Validate and return `(cluster_key, base_cluster_ref)` from a proposal HITL origin."""
    key = str(origin.get("cluster_key") or "").strip()
    base_cref = _base_cluster_ref(str(origin.get("cluster_ref") or origin.get("ref") or "").strip())
    if not key or not base_cref:
        raise work_items_mod.WorkItemError(
            "telemetry_cluster origin is missing cluster_key or cluster_ref", "usage"
        )
    return key, base_cref


def apply_proposal_answer(
    q: work_items_mod.WorkItems,
    origin: dict[str, Any],
    choice: str,
    *,
    by: str,
    text: str | None = None,
    priority: str | None = None,
    config: dict[str, Any] | None = None,
    now_dt: dt.datetime | None = None,
    body: str | None = None,
) -> dict[str, Any]:
    """Apply an owner's `accept` or `decline` answer on a `telemetry_cluster` proposal HITL item."""
    if choice not in ("accept", "decline"):
        raise work_items_mod.WorkItemError(
            f"unsupported telemetry proposal choice {choice!r}; expected accept or decline", "usage"
        )
    key, base_cref = validate_proposal_origin(origin)

    cfg = effective_config(config)
    auto_promote_repos = [str(r).strip() for r in (cfg.get("auto_promote_repos") or []) if str(r).strip()]
    eff_priority = priority or cfg["priority"]
    if eff_priority not in work_items_mod.PRIORITIES:
        raise work_items_mod.WorkItemError(f"invalid telemetry triage priority {eff_priority!r}", "usage")

    all_items = q.all()
    existing_cluster_refs: set[str] = set()
    open_cluster: dict[str, Any] | None = None
    origin_member_ids = {str(mid) for mid in (origin.get("member_ids") or []) if mid}
    members: list[dict[str, Any]] = []
    for item in all_items:
        iref = str(item.get("ref") or "")
        if iref.startswith(CLUSTER_REF_PREFIX) and _base_cluster_ref(iref) == base_cref:
            existing_cluster_refs.add(iref)
            if item.get("status") in OPEN_CLUSTER_STATES and open_cluster is None:
                open_cluster = item
        if item.get("status") != "intake":
            continue
        if (item.get("bucket") or work_items_mod.DEFAULT_BUCKET) != "telemetry":
            continue
        item_key = cluster_key_for(item, auto_promote_repos=auto_promote_repos)[0]
        if item_key == key or item["_id"] in origin_member_ids:
            members.append(item)

    if choice == "decline":
        reason = (text or "").strip() or f"Declined telemetry proposal {key}"
        rc = "keep_gate" if key.startswith("permission:") else None
        archived_ids: list[str] = []
        for m in members:
            q.archive(m["_id"], by=by, reason=reason, now_dt=now_dt, reason_code=rc)
            archived_ids.append(m["_id"])
        return {
            "action": "decline",
            "cluster_key": key,
            "cluster_ref": base_cref,
            "archived_ids": archived_ids,
        }

    # choice == "accept"
    if open_cluster is not None:
        cref = str(open_cluster.get("ref") or base_cref)
        archived_ids = []
        for m in members:
            if m["_id"] == open_cluster["_id"]:
                continue
            q.archive(m["_id"], by=by, reason=f"clustered into {cref}", now_dt=now_dt)
            archived_ids.append(m["_id"])
        return {
            "action": "accept",
            "cluster_key": key,
            "cluster_ref": cref,
            "promoted_id": open_cluster["_id"],
            "auto_start": False,
            "already_open": True,
            "archived_ids": archived_ids,
        }

    repos: list[str] = []
    if isinstance(origin.get("repos"), list):
        repos = [str(r).strip() for r in origin["repos"] if isinstance(r, str) and str(r).strip()]
    elif isinstance(origin.get("target_repo"), str) and origin["target_repo"].strip() not in ("", "unscoped"):
        repos = [r.strip() for r in origin["target_repo"].split("+") if r.strip()]
    else:
        for m in members:
            for r in m.get("repos") or []:
                if isinstance(r, str) and r.strip() and r.strip() not in repos:
                    repos.append(r.strip())

    cref = _next_wave_ref(base_cref, existing_cluster_refs)
    total_events = sum(parse_signal_header(m)["event_count"] for m in members) if members else 1
    summary = (
        _format_cluster_summary(key, members, total_events, is_proposal=False)
        if members
        else ((body or "").strip() or f"Accepted telemetry proposal `{key}`.")
    )
    title = (
        f"[telemetry-proposal] {key} ({len(members)} signal(s), {total_events} event(s))"[:120]
        if members
        else f"[telemetry-proposal] {key}"[:120]
    )
    reason = (text or "").strip() or f"accepted telemetry proposal {key} at {eff_priority}"
    promoted_id, current_status, archived_ids = _create_and_accept_cluster_item(
        q,
        cref=cref,
        title=title,
        summary=summary,
        repos=repos,
        priority=eff_priority,
        by=by,
        reason=reason,
        members=members,
        now_dt=now_dt,
    )
    return {
        "action": "accept",
        "cluster_key": key,
        "cluster_ref": cref,
        "promoted_id": promoted_id,
        "priority": eff_priority,
        "status": current_status,
        "auto_start": current_status in ACTIVE_CLUSTER_STATES,
        "archived_ids": archived_ids,
    }


def _proposal_state(sr: Path | None) -> tuple[set[str], dict[str, dt.datetime]]:
    if sr is None:
        return set(), {}
    open_keys: set[str] = set()
    latest_closed_at: dict[str, dt.datetime] = {}
    for entry in hitl.list_items(sr, status=None):
        origin = entry.get("origin") or {}
        if origin.get("source") != "autopilot:telemetry_proposal" or not origin.get("cluster_key"):
            continue
        ck = str(origin["cluster_key"])
        if entry.get("status") == "open":
            open_keys.add(ck)
        else:
            closed_dt = _parse_iso_dt(entry.get("updated_at") or entry.get("created_at"))
            if closed_dt is not None:
                prev = latest_closed_at.get(ck)
                if prev is None or closed_dt > prev:
                    latest_closed_at[ck] = closed_dt
    return open_keys, latest_closed_at


def triage(
    q: work_items_mod.WorkItems,
    *,
    sr: Path | None = None,
    config: dict[str, Any] | None = None,
    apply: bool = False,
    by: str = "autopilot:telemetry",
    now_dt: dt.datetime | None = None,
    hitl_open: Callable[..., dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Run telemetry pre-triage, clustering, proposal aggregation, and low-priority promotion."""
    cfg = effective_config(config)
    priority = cfg["priority"]
    if priority not in work_items_mod.PRIORITIES:
        raise work_items_mod.WorkItemError(f"invalid telemetry triage priority {priority!r}", "usage")
    stale_days = int(cfg["stale_days"])
    disabled_hosts = {str(h).strip().lower() for h in (cfg.get("disabled_hosts") or []) if str(h).strip()}
    auto_promote_repos = [str(r).strip() for r in (cfg.get("auto_promote_repos") or []) if str(r).strip()]
    auto_promote_set = set(auto_promote_repos)
    proposal_kinds = {str(k).strip().lower() for k in (cfg.get("proposal_kinds") or []) if str(k).strip()}
    min_cluster_items = max(1, int(cfg.get("min_cluster_items") or 1))
    max_active_clusters = max(0, int(cfg.get("max_active_clusters") if cfg.get("max_active_clusters") is not None else 1))

    archived: list[dict[str, Any]] = []
    promoted: list[dict[str, Any]] = []
    proposals: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    clusters_out: list[dict[str, Any]] = []

    # 1. Stale idle telemetry archival (reuses existing `WorkItems.archive_stale`).
    stale_res = q.archive_stale(
        bucket="telemetry",
        days=stale_days,
        by=by,
        dry_run=not apply,
        now_dt=now_dt,
    )
    stale_ids = {a.get("id") for a in (stale_res.get("archived") or []) if a.get("id")}

    # 2. Load remaining open telemetry intake items and existing cluster items (own project only).
    all_items = q.own_project_items() if hasattr(q, "own_project_items") else q.all()
    ref_by_id = {it["_id"]: it.get("ref") for it in all_items}
    for entry in stale_res.get("archived") or []:
        eid = entry.get("id")
        archived.append({
            "id": eid,
            "ref": entry.get("ref") or ref_by_id.get(eid),
            "reason": f"idle telemetry item for >{stale_days}d",
        })
    active_cluster_bases: set[str] = set()
    owner_held_cluster_bases: set[str] = set()
    closed_cluster_at: dict[str, dt.datetime] = {}
    existing_cluster_refs_by_base: dict[str, set[str]] = {}
    candidates: list[dict[str, Any]] = []
    for item in all_items:
        iref = str(item.get("ref") or "")
        if iref.startswith(CLUSTER_REF_PREFIX):
            base_ref = _base_cluster_ref(iref)
            existing_cluster_refs_by_base.setdefault(base_ref, set()).add(iref)
            st = item.get("status")
            if st in ACTIVE_CLUSTER_STATES:
                active_cluster_bases.add(base_ref)
            elif st in OWNER_HELD_CLUSTER_STATES:
                owner_held_cluster_bases.add(base_ref)
            elif st in work_items_mod.CLOSED_PRE_RELEASE_STATES:
                cdt = _closed_cluster_dt(item)
                if cdt is not None:
                    prev = closed_cluster_at.get(base_ref)
                    if prev is None or cdt > prev:
                        closed_cluster_at[base_ref] = cdt
        if item.get("status") != "intake":
            continue
        if (item.get("bucket") or work_items_mod.DEFAULT_BUCKET) != "telemetry":
            continue
        if item["_id"] in stale_ids:
            continue
        candidates.append(item)

    # 3. Auto-archive fixed or disabled-host-only signals before clustering.
    remaining: list[dict[str, Any]] = []
    for item in sorted(candidates, key=work_items_mod.sort_key):
        reason = classify_archive_reason(item, disabled_hosts=disabled_hosts)
        if reason is not None:
            if apply:
                q.archive(item["_id"], by=by, reason=reason, now_dt=now_dt)
            archived.append({
                "id": item["_id"],
                "ref": item.get("ref"),
                "label": _item_ref_label(item),
                "reason": reason,
            })
        else:
            remaining.append(item)

    # 4. Cluster remaining signals structurally.
    grouped: dict[str, dict[str, Any]] = {}
    for item in remaining:
        key, kind, component, target_repo = cluster_key_for(item, auto_promote_repos=auto_promote_repos)
        meta = parse_signal_header(item)
        bucket = grouped.setdefault(key, {
            "key": key,
            "kind": kind,
            "component": component,
            "target_repo": target_repo,
            "items": [],
            "total_events": 0,
        })
        bucket["items"].append(item)
        bucket["total_events"] += meta["event_count"]

    active_count = len(active_cluster_bases)
    existing_proposal_keys, closed_proposal_at = _proposal_state(sr)

    # Deterministic order: larger clusters first, then total events, then key.
    ordered = sorted(
        grouped.values(),
        key=lambda g: (-len(g["items"]), -g["total_events"], g["key"]),
    )
    for grp in ordered:
        key = grp["key"]
        members = grp["items"]
        total_events = grp["total_events"]
        target_repo = grp["target_repo"]
        base_cref = cluster_ref(key)
        cref = base_cref
        is_proposal = grp["kind"] in proposal_kinds
        action = "deferred"

        if is_proposal:
            action = "proposal"
            summary = _format_cluster_summary(key, members, total_events, is_proposal=True)
            opened_hitl = None
            already_open = key in existing_proposal_keys
            suppressed = False
            if not already_open:
                if base_cref in active_cluster_bases or base_cref in owner_held_cluster_bases:
                    suppressed = True
                else:
                    prior_candidates = [
                        dt_val for dt_val in (closed_proposal_at.get(key), closed_cluster_at.get(base_cref))
                        if dt_val is not None
                    ]
                    if prior_candidates:
                        prior_at = max(prior_candidates)
                        has_newer = any(
                            (adt is not None and adt > prior_at)
                            for adt in (_member_arrival_dt(m) for m in members)
                        )
                        if not has_newer:
                            suppressed = True
            if apply and not already_open and not suppressed and hitl_open is not None:
                member_entries: list[dict[str, Any]] = []
                cluster_hosts: list[str] = []
                for m in members[:50]:
                    m_meta = parse_signal_header(m)
                    for h in m_meta["hosts"]:
                        if h not in cluster_hosts:
                            cluster_hosts.append(h)
                    member_entries.append({
                        "id": m["_id"],
                        "label": _item_ref_label(m),
                        "ref": str(m.get("ref") or ""),
                        "title": str(m.get("title") or "").strip()[:160],
                        "events": m_meta["event_count"],
                        "hosts": m_meta["hosts"],
                    })
                repos_list = [target_repo] if target_repo and target_repo != "unscoped" else []
                payload = {
                    "kind": "telemetry_proposal",
                    "cluster_key": key,
                    "cluster_ref": base_cref,
                    "signal_kind": grp["kind"],
                    "component": grp["component"],
                    "target_repo": target_repo,
                    "repos": repos_list,
                    "signal_count": len(members),
                    "total_events": total_events,
                    "hosts": cluster_hosts,
                    "members": member_entries,
                    "choice_effects": {
                        "accept": {
                            "label": "接受并立项",
                            "effect": f"将该聚类创建为 {priority} 级改进工作项（auto_start=True）并归档当前 {len(members)} 条成员信号。",
                            "reversible": True,
                            "next": "autopilot 自动拉起分支修复",
                        },
                        "decline": {
                            "label": "拒绝并归档",
                            "effect": f"拒绝该提案并归档当前 {len(members)} 条成员信号，后续除非出现更新信号否则不再提醒。",
                            "reversible": False,
                            "next": "归档成员信号，不创建工作项",
                        },
                    },
                }
                opened_hitl = hitl_open(
                    hitl_type="triage_decision",
                    title=f"Telemetry proposal: {key} ({len(members)} signal(s))",
                    body=summary,
                    choices=["accept", "decline"],
                    payload=payload,
                    admission_class="explicit_review",
                    human_review_required=True,
                    origin={
                        "kind": "record",
                        "record_kind": "telemetry_cluster",
                        "ref": base_cref,
                        "source": "autopilot:telemetry_proposal",
                        "cluster_key": key,
                        "cluster_ref": base_cref,
                        "target_repo": target_repo,
                        "member_ids": [m["_id"] for m in members],
                    },
                )
                existing_proposal_keys.add(key)
            proposals.append({
                "cluster_key": key,
                "cluster_ref": base_cref,
                "item_count": len(members),
                "total_events": total_events,
                "already_open": already_open,
                "suppressed": suppressed,
                "hitl_id": opened_hitl.get("id") if isinstance(opened_hitl, dict) else None,
            })
        elif target_repo in auto_promote_set:
            if base_cref in active_cluster_bases:
                action = "cluster_active"
                deferred.append({"cluster_key": key, "reason": "cluster_active", "item_count": len(members)})
            elif base_cref in owner_held_cluster_bases:
                action = "owner_held"
                deferred.append({"cluster_key": key, "reason": "owner_held", "item_count": len(members)})
            elif base_cref in closed_cluster_at and not any(
                (adt is not None and adt > closed_cluster_at[base_cref])
                for adt in (_member_arrival_dt(m) for m in members)
            ):
                action = "suppressed_after_close"
                deferred.append({"cluster_key": key, "reason": "suppressed_after_close", "item_count": len(members)})
            elif len(members) < min_cluster_items:
                action = "below_threshold"
                deferred.append({"cluster_key": key, "reason": "below_threshold", "item_count": len(members)})
            elif active_count >= max_active_clusters:
                action = "cap_reached"
                deferred.append({"cluster_key": key, "reason": "cap_reached", "item_count": len(members)})
            else:
                cref = _next_wave_ref(base_cref, existing_cluster_refs_by_base.get(base_cref, set()))
                action = "promote"
                summary = _format_cluster_summary(key, members, total_events, is_proposal=False)
                title = f"[telemetry-cluster] {key} ({len(members)} signal(s), {total_events} event(s))"[:120]
                promoted_id = None
                promoted_ok = not apply
                if apply:
                    promoted_id, current_status, _archived = _create_and_accept_cluster_item(
                        q,
                        cref=cref,
                        title=title,
                        summary=summary,
                        repos=[target_repo],
                        priority=priority,
                        by=by,
                        reason=f"auto-promoted telemetry cluster {key} at {priority}",
                        members=members,
                        now_dt=now_dt,
                    )
                    if current_status in ACTIVE_CLUSTER_STATES:
                        promoted_ok = True
                    else:
                        action = "deferred"
                        deferred.append({
                            "cluster_key": key,
                            "reason": f"unexpected_status:{current_status}",
                            "item_count": len(members),
                        })
                if promoted_ok:
                    active_count += 1
                    active_cluster_bases.add(base_cref)
                    existing_cluster_refs_by_base.setdefault(base_cref, set()).add(cref)
                    promoted.append({
                        "id": promoted_id,
                        "cluster_key": key,
                        "cluster_ref": cref,
                        "repo": target_repo,
                        "priority": priority,
                        "auto_start": True,
                        "item_count": len(members),
                        "total_events": total_events,
                        "member_ids": [m["_id"] for m in members],
                    })
        else:
            deferred.append({
                "cluster_key": key,
                "reason": "non_auto_repo" if target_repo != "unscoped" else "unscoped",
                "target_repo": target_repo,
                "item_count": len(members),
            })

        clusters_out.append({
            "cluster_key": key,
            "cluster_ref": cref,
            "kind": grp["kind"],
            "component": grp["component"],
            "target_repo": target_repo,
            "action": action,
            "item_count": len(members),
            "total_events": total_events,
        })

    return {
        "dry_run": not apply,
        "priority": priority,
        "counts": {
            "scanned": len(candidates) + len(stale_ids),
            "archived": len(archived),
            "clusters": len(clusters_out),
            "promoted": len(promoted),
            "proposals": len(proposals),
            "deferred": len(deferred),
        },
        "archived": archived,
        "promoted": promoted,
        "proposals": proposals,
        "deferred": deferred,
        "clusters": clusters_out,
    }
