"""The read-only landscape snapshot (`delivery.py status`) and the workbench page (`workbench render`).

`snapshot` combines existing readers (autopilot status, the run store, HITL items, unified work items,
leases, the quota snapshot) into one dict. It writes nothing: no exit flush, no migration,
no lock file, and no cross-machine sync. A section that cannot be read becomes a warning and an empty
section, so one broken source never hides the rest.

`render_page` loads the workbench ports by path, as core loads the admission reader:
- `adapters/*/workbench/renderer.py` (exactly one, or $LOOME_WORKBENCH_RENDERER): `render(snapshot) -> str`;
- `adapters/*/workbench/links.py` (any number): `open_with(run) -> [{"label", "command"?, "url"?}]` for one
  run row; an adapter answers only for the hosts it knows, so host-specific links stay in that adapter.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import acceptance
import autopilot
import branch_sync
import callbacks as callbacks_mod
import leases
import quota_runs
import work_items
import worktree_bind
from core.handoff import drafts as handoff_drafts
from core.handoff import hitl
from core.handoff import relay as callback_relay
from core.workflow import failure_triage, stops
from core.workflow.run_store import RunStore, default_db_path

LOOME_ROOT = Path(__file__).resolve().parents[2]
RENDERER_ENV = "LOOME_WORKBENCH_RENDERER"
CLOSED_WORK_ITEMS = ("done", "cancelled", "released", "declined", "duplicate", "archived")
WORK_ITEMS_PER_STATE = 25
RUN_KEYS = ("run_id", "kind", "status", "work_item_ref", "host", "pool", "task_type", "worktree", "branch",
            "session_id", "wait_reason", "resume_after", "error_code", "error_detail", "attempts",
            "created_at", "updated_at")
HITL_KEYS = ("id", "hitl_type", "title", "body", "urgency", "deadline", "origin", "recommended", "choices",
             "created_at", "updated_at", "outcome", "payload", "gate", "hard_gate", "denials", "apply_status",
             "review", "git_stats", "quick_replies", "admission_class", "questions", "binding")


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def snapshot(state_root: Path | str, *, db: Any = None, project: str | None = None,
             lease_dir: Path | None = None, reader: Any = None, now: dt.datetime | None = None,
             full: bool = False, repro_cannot: Callable[[dict], str | None] | None = None) -> dict:
    """One JSON-ready view of the whole landscape. `db` is the data store (`data.Data`) or None.

    Work item counts always cover every item; the open list keeps WORK_ITEMS_PER_STATE per state unless `full`."""
    sr = Path(state_root)
    now = now or dt.datetime.now(dt.timezone.utc)
    warnings: list[str] = []

    def section(name: str, fn: Callable[[], Any], default: Any) -> Any:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - one unreadable source must not hide the others
            warnings.append(f"{name}: {type(exc).__name__}: {exc}")
            return default

    empty_work_items = {
        "counts": {},
        "queue_counts": {"actionable_intake": 0, "auto_processing": 0, "waiting_conditions": 0, "deferred": 0},
        "open": [],
        "auto_declined": [],
    }
    ap = section("autopilot", lambda: autopilot.status(sr, reader=reader, now=now), {})
    warnings.extend(ap.get("warnings") or [])
    raw_runs = section("runs", lambda: _runs_raw(sr), [])
    runs = _project_runs(raw_runs)
    hitl_items = section("hitl", lambda: _hitl(sr), [])
    notices = section("notices", lambda: _notices(sr), [])
    ops_recovery = section("ops_recovery", lambda: hitl.list_ops_recovery(sr, status="open"), [])
    # Items a run or a decision points at are always listed, so the page can draw them.
    keep = {r.get("work_item_ref") for rows in runs.values() for r in rows}
    keep |= {(h.get("origin") or {}).get("ref") for h in hitl_items}
    wi_data = (section("work_items", lambda: _work_items(db, project, full, keep, sr=sr, repro_cannot=repro_cannot), empty_work_items)
               if db else empty_work_items)
    runs_by_id = {str(r["run_id"]): r for r in raw_runs if r.get("run_id")}
    wi_all_briefs = [*(wi_data.get("open") or ()), *(wi_data.get("referenced") or ())]
    h4_groups = section(
        "h4_groups",
        lambda: acceptance.group_h4_items(hitl_items, runs_by_id, wi_all_briefs, db=db, state_root=sr),
        [],
    )
    return {
        "generated_at": _iso(now),
        "enabled": ap.get("enabled"),
        "admission": ap.get("admission"),
        "budget": ap.get("budget"),
        "slots": ap.get("slots") or {},
        "active_maintenance": ap.get("active_maintenance"),
        "active_self_applies": ap.get("active_self_applies") or (
            [ap["active_maintenance"]] if ap.get("active_maintenance") else []
        ),
        "last_tick": ap.get("last_tick"),
        "runs": runs,
        "hitl": hitl_items,
        "h4_groups": h4_groups,
        "notices": notices,
        "ops_recovery": ops_recovery,
        "counts": {
            "hitl_open": len(hitl_items),
            "notices_open": len(notices),
            "ops_recovery_open": len(ops_recovery),
        },
        "work_items": wi_data,
        "session_work_items": section("session_work_items", lambda: stops.work_rows(sr, project=project), []),
        "worktrees": section("worktrees", lambda: worktree_bind.list_bindings(sr), []),
        "branch_sync": section("branch_sync", lambda: branch_sync.read_status(sr), None),
        "lease_dir": str(lease_dir) if lease_dir and lease_dir != sr / "runtime" / "leases" else None,
        "leases": section("leases", lambda: _leases(lease_dir), []),
        "quota": section("quota", lambda: _quota(sr, now), None),
        "archive": section("archive", lambda: callbacks_mod.list_archive(sr, limit=50), []),
        "callbacks_pending": section("callbacks_pending", lambda: _callbacks_pending(sr), {"drafts": [], "relay": []}),
        "external_waits": section("external_waits", lambda: _external_waits(sr), []),
        "warnings": warnings,
    }


def _external_waits(sr: Path) -> list[dict]:
    path = default_db_path(sr)
    if not path.is_file():
        return []
    store = RunStore(path, read_only=True)
    return store.list_external_waits(limit=200)


def _callbacks_pending(sr: Path) -> dict[str, list[dict]]:
    drafts_out = [
        {
            "id": d.get("id"),
            "adapter": d.get("adapter"),
            "target_kind": d.get("target_kind"),
            "target": d.get("target"),
            "title": d.get("title"),
            "work_item_id": d.get("work_item_id"),
            "event_name": d.get("event_name"),
            "status": d.get("status"),
            "g1_clean": bool((d.get("g1_scan") or {}).get("clean", True)),
            "g2_allowed": bool((d.get("g2_allowlist") or {}).get("allowed", True)),
            "payload_sha256": d.get("payload_sha256"),
            "created_at": d.get("created_at"),
        }
        for d in handoff_drafts.list_drafts(sr, status="pending")
    ]
    relay_out = [
        {
            "relay_id": r.get("relay_id"),
            "adapter": r.get("adapter"),
            "target_kind": r.get("target_kind"),
            "target": r.get("target"),
            "title": r.get("title"),
            "work_item_id": r.get("work_item_id"),
            "event_name": r.get("event_name"),
            "mode": r.get("mode"),
            "status": r.get("status"),
            "error": r.get("error"),
            "created_at": r.get("created_at"),
        }
        for r in callback_relay.list_relay(sr, status="all")
        if r.get("status") in ("pending", "failed")
    ]
    return {"drafts": drafts_out, "relay": relay_out}


def _runs_raw(sr: Path) -> list[dict]:
    path = default_db_path(sr)
    if not path.is_file():
        return []
    return list(RunStore(path, read_only=True).list_runs(limit=autopilot.BIG))


def _project_runs(rows: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for row in rows:
        out.setdefault(row["status"], []).append({k: row.get(k) for k in RUN_KEYS})
    return out


def _runs(sr: Path) -> dict[str, list[dict]]:
    return _project_runs(_runs_raw(sr))


def _hitl(sr: Path) -> list[dict]:
    return [{k: item.get(k) for k in HITL_KEYS} for item in hitl.list_items(sr, status="open", include_notices=False)]


def _notices(sr: Path) -> list[dict]:
    return [{k: item.get(k) for k in HITL_KEYS}
            for item in hitl.list_items(sr, status="open") if hitl.is_notice(item)]


def _work_item_brief(item: dict) -> dict:
    """`work_items.brief(item)` plus compact `prep` summary/confidence/digest/questions when `prep` is fresh."""
    row = work_items.brief(item)
    if work_items.prep_state(item) == "fresh":
        prep = item.get("prep") or {}
        compact_prep: dict[str, Any] = {
            k: prep[k] for k in ("type", "summary", "confidence", "path", "questions")
            if prep.get(k) not in (None, [], "")
        }
        digest = prep.get("digest")
        if isinstance(digest, dict):
            compact_digest = {
                k: digest[k] for k in work_items.DIGEST_KEYS
                if digest.get(k) not in (None, [], "")
            }
            if compact_digest:
                compact_prep["digest"] = compact_digest
        if compact_prep:
            row["prep"] = compact_prep
    return row


def escalated_work_item_ids(sr: Path | None) -> set[str]:
    if sr is None:
        return set()
    ids: set[str] = set()
    try:
        ids.update(
            str(f["work_item"])
            for f in failure_triage.list_failures(sr, states=("escalated_hitl",))
            if f.get("work_item")
        )
    except Exception:  # noqa: BLE001 - unreadable failure triage never hides status
        pass
    try:
        for rec in hitl.list_ops_recovery(sr, status="open"):
            if str(rec.get("source") or "").startswith("failure_triage:"):
                wi = (rec.get("binding") or {}).get("work_item_id")
                if wi:
                    ids.add(str(wi))
    except Exception:  # noqa: BLE001
        pass
    return ids


def _work_items(
    db: Any,
    project: str | None,
    full: bool,
    keep: set,
    *,
    sr: Path | None = None,
    repro_cannot: Callable[[dict], str | None] | None = None,
) -> dict:
    q = work_items.WorkItems(db, project, None)
    items = q.all()
    counts: dict[str, int] = {}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    live = sorted((i for i in items if i["status"] not in CLOSED_WORK_ITEMS), key=work_items.sort_key)
    shown: list[dict] = []
    per_state: dict[str, int] = {}
    keep_refs = {k for k in keep if k}
    for item in live:
        per_state[item["status"]] = per_state.get(item["status"], 0) + 1
        keys = {item.get("_id"), item.get("_alias"), (item.get("_numbers") or {}).get("number"),
                (item.get("_numbers") or {}).get("full_number")} - {None}
        if full or per_state[item["status"]] <= WORK_ITEMS_PER_STATE or bool(keys & keep_refs):
            shown.append(item)
    shown_ids = {i["_id"] for i in shown}
    # Pull in any parent work_item referenced by `shown` items so graph/list views can resolve labels.
    extra_keep = set(keep_refs)
    for item in shown:
        if item.get("parent"):
            extra_keep.add(item["parent"])
    referenced_raw = [
        i for i in items
        if i["_id"] not in shown_ids
        and bool(({i.get("_id"), i.get("_alias"), (i.get("_numbers") or {}).get("number"),
                   (i.get("_numbers") or {}).get("full_number")} - {None}) & extra_keep)
    ]
    from core.store import model as store_model
    open_recs = [
        rec for rec in (db.q(kind="work_item") or [])
        if (rec.get("data") or {}).get("status") not in CLOSED_WORK_ITEMS
        and (not project or store_model.matches_project(rec.get("data") or {}, project, allow_unscoped=True))
    ]
    pre_fn = getattr(work_items, "collect_pre_release_for_work_items", None)
    pre_by_wi = pre_fn(db, open_recs) if (open_recs and callable(pre_fn)) else {}
    enrich_pool = [*live, *referenced_raw]
    rec_map, blockers = q._enrich_links(enrich_pool)
    # Include work_items referenced via outgoing `derived_from` links from `shown` items.
    derived_keep: set[str] = set()
    for item in shown:
        rec = rec_map.get(item["_id"]) or {}
        for edge in (rec.get("links") or {}).get("out") or []:
            if edge.get("rel") == "derived_from" and edge.get("dst"):
                derived_keep.add(str(edge["dst"]))
    if derived_keep:
        already = shown_ids | {i["_id"] for i in referenced_raw}
        new_refs = [
            i for i in items
            if i["_id"] not in already
            and bool(({i.get("_id"), i.get("_alias"), (i.get("_numbers") or {}).get("number"),
                       (i.get("_numbers") or {}).get("full_number")} - {None}) & derived_keep)
        ]
        if new_refs:
            referenced_raw.extend(new_refs)
            unfetched = [i for i in new_refs if i["_id"] not in rec_map]
            if unfetched:
                enrich_pool.extend(unfetched)
                rec_map, blockers = q._enrich_links(enrich_pool)
    pre_out_map = q._pre_release_links_from(rec_map, enrich_pool)
    now_iso = work_items.now()

    queue_counts = {"actionable_intake": 0, "auto_processing": 0, "waiting_conditions": 0, "deferred": 0}
    reasons_by_id: dict[str, list[str]] = {}
    auto_handled_by_id: dict[str, bool] = {}
    escalated_ids = escalated_work_item_ids(sr)
    for i in live:
        if (i.get("bucket") or work_items.DEFAULT_BUCKET) != work_items.DEFAULT_BUCKET:
            continue
        if i["status"] not in work_items.OPEN_STATES:
            continue
        b = blockers.get(i["_id"], [])
        pre_out = pre_out_map.get(i["_id"]) or {}
        pre_links = [*pre_out.get("blocks_release", ()), *pre_out.get("warns_release", ())]
        reasons = work_items.gating_reasons(i, b, pre_links, now_iso=now_iso)
        reasons_by_id[i["_id"]] = reasons
        is_overdue = work_items.is_overdue_revisit(i, now_iso)
        auto_handled = work_items.is_agent_auto_handled(
            i, repro_cannot=repro_cannot, escalated_ids=escalated_ids, gated=bool(reasons)
        )
        auto_handled_by_id[i["_id"]] = auto_handled
        if reasons:
            queue_counts["waiting_conditions"] += 1
        elif auto_handled:
            queue_counts["auto_processing"] += 1
        elif i["status"] in ("deferred", "needs_info") and not is_overdue:
            queue_counts["deferred"] += 1
        elif i["status"] == "intake" or (i["status"] in ("deferred", "needs_info") and is_overdue):
            queue_counts["actionable_intake"] += 1

    def _enriched_brief(i: dict) -> dict:
        b = blockers.get(i["_id"], [])
        pre_out = pre_out_map.get(i["_id"]) or {}
        pre_links = [*pre_out.get("blocks_release", ()), *pre_out.get("warns_release", ())]
        view_item = dict(i)
        if b:
            view_item["blocked_by"] = b
        if pre_out.get("blocks_release"):
            view_item["blocks_release"] = pre_out["blocks_release"]
        if pre_out.get("warns_release"):
            view_item["warns_release"] = pre_out["warns_release"]
        rec = rec_map.get(i["_id"]) or {}
        derived_ids = [
            str(e["dst"]) for e in (rec.get("links") or {}).get("out") or []
            if e.get("rel") == "derived_from" and e.get("dst")
        ]
        if derived_ids:
            view_item["derived_from"] = list(dict.fromkeys(derived_ids))
        cached = reasons_by_id.get(i["_id"])
        view_item["_gating_reasons"] = cached if cached is not None else work_items.gating_reasons(
            i, b, pre_links, now_iso=now_iso
        )
        cached_auto = auto_handled_by_id.get(i["_id"])
        view_item["_agent_auto_handled"] = (
            cached_auto
            if cached_auto is not None
            else work_items.is_agent_auto_handled(
                i, repro_cannot=repro_cannot, escalated_ids=escalated_ids,
                gated=bool(view_item["_gating_reasons"]),
            )
        )
        return _work_item_brief(view_item)

    referenced = [_enriched_brief(i) for i in referenced_raw]
    open_briefs = []
    for i in shown:
        row = _enriched_brief(i)
        pre = pre_by_wi.get(i.get("_id"))
        if pre and (pre["open_hard"] or pre["open_soft"]):
            row["pre_release"] = {
                "hard_open": len(pre["open_hard"]),
                "soft_open": len(pre["open_soft"]),
                "unconfirmed": len(pre["unconfirmed"]),
                "items": [
                    {k: p[k] for k in ("number", "full_number", "alias", "id", "title", "status", "mode",
                                       "confirmed", "trigger") if k in p}
                    for p in (*pre["open_hard"], *pre["open_soft"])
                ],
            }
        open_briefs.append(row)
    return {"counts": counts, "queue_counts": queue_counts, "open_total": len(live), "truncated": len(shown) < len(live),
            "open": open_briefs,
            **({"referenced": referenced} if referenced else {}),
            # Bugs declined because the autopilot could not reproduce them, newest first.
            "auto_declined": [work_items.brief(i) for i in sorted(
                (i for i in items if work_items.auto_declined(i)), key=lambda i: i.get("decided_at") or "", reverse=True)]}


def _leases(lease_dir: Path | None) -> list[dict]:
    if lease_dir is None or not lease_dir.is_dir():
        return []
    # Not `leases.run`: it takes the directory lock, which creates the lock file. Reads need no lock.
    view = leases.cmd_status(leases.Store(lease_dir), SimpleNamespace(resource=None))
    keys = ("holder", "task", "priority", "reason", "acquired_at", "expires_at", "expired")
    return [{"resource": r["resource"], "queue": len(r["queue"]),
             **({k: r["lease"].get(k) for k in keys} if r["lease"] else {"holder": None})}
            for r in view["resources"]]


def _quota(sr: Path, now: dt.datetime) -> dict:
    view = quota_runs.quota_status(sr, quota_runs.load_config(), refresh=False, now=now)
    return {"snapshot_at": view["snapshot_at"], "stale": view["snapshot_stale"], "errors": view["errors"],
            "pools": {name: {k: p.get(k) for k in ("host", "enabled", "pace_surplus", "stale", "buckets", "circuit_breaker")}
                      for name, p in view["pools"].items()}}


# -- workbench ports ----------------------------------------------------------------------


def _load(path: Path):
    spec = importlib.util.spec_from_file_location(f"loome_workbench_{abs(hash(str(path)))}", path)
    if spec is None or spec.loader is None:
        raise autopilot.AutopilotError(f"cannot load workbench plugin {path}")
    mod = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # loading a plugin must not leave bytecode in its tree
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = previous
    return mod


def adapters_root() -> Path:
    return Path(os.environ.get("LOOME_ADAPTERS_ROOT") or LOOME_ROOT / "adapters")


def load_renderer(root: Path | None = None):
    """$LOOME_WORKBENCH_RENDERER, else the only installed `adapters/*/workbench/renderer.py`."""
    env = os.environ.get(RENDERER_ENV)
    if env:
        path = Path(env).expanduser()
        if not path.is_file():
            raise autopilot.AutopilotError(f"{RENDERER_ENV} points to a missing file: {path}", "usage")
    else:
        found = sorted(p for p in (root or adapters_root()).glob("*/workbench/renderer.py") if p.is_file())
        if len(found) != 1:
            names = ", ".join(str(p) for p in found) or "(none installed)"
            raise autopilot.AutopilotError(
                f"expected exactly one workbench renderer, found: {names}; set {RENDERER_ENV}", "usage")
        path = found[0]
    mod = _load(path)
    if not callable(getattr(mod, "render", None)):
        raise autopilot.AutopilotError(f"workbench renderer {path} has no render()")
    return mod


def with_open_links(snap: dict, warnings: list[str], root: Path | None = None) -> dict:
    """A copy of the snapshot whose runs carry `open`: the links every installed host adapter offers."""
    modules = []
    for path in sorted(p for p in (root or adapters_root()).glob("*/workbench/links.py") if p.is_file()):
        try:
            mod = _load(path)
            if callable(getattr(mod, "open_with", None)):
                modules.append(mod)
        except Exception as exc:  # noqa: BLE001 - a broken link plugin only loses its links
            warnings.append(f"workbench links {path.parent.parent.name}: {type(exc).__name__}: {exc}")
    runs = {}
    for status, rows in (snap.get("runs") or {}).items():
        runs[status] = []
        for row in rows:
            links: list[dict] = []
            for mod in modules:
                try:
                    links.extend(mod.open_with(row) or [])
                except Exception as exc:  # noqa: BLE001
                    warnings.append(f"workbench links {mod.__name__}: {type(exc).__name__}: {exc}")
            runs[status].append({**row, "open": links})
    return {**snap, "runs": runs}


def default_page_path(sr: Path) -> Path:
    return sr / "workbench" / "workbench.md"


def render_page(snap: dict, out: Path, warnings: list[str], root: Path | None = None) -> dict:
    """Render the snapshot through the installed renderer and write the page atomically (0600)."""
    renderer = load_renderer(root)
    text = renderer.render(with_open_links(snap, warnings, root))
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{out.name}.", dir=str(out.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, out)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return {"path": str(out), "bytes": len(text.encode("utf-8")), "generated_at": snap.get("generated_at")}
