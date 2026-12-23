"""The read-only landscape snapshot (`delivery.py status`) and the workbench page (`workbench render`).

`snapshot` combines existing readers (autopilot status, the run store, HITL items, the intake queue,
iterations, leases, the quota snapshot) into one dict. It writes nothing: no exit flush, no migration,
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

import autopilot
import branch_sync
import callbacks as callbacks_mod
import intake
import leases
import quota_runs
import worktree_bind
from core.handoff import drafts as handoff_drafts
from core.handoff import hitl
from core.handoff import relay as callback_relay
from core.workflow import stops
from core.workflow.run_store import RunStore, default_db_path

LOOME_ROOT = Path(__file__).resolve().parents[2]
RENDERER_ENV = "LOOME_WORKBENCH_RENDERER"
CLOSED_ITERATIONS = ("done", "cancelled", "released")  # the same set feedback.py skips
INTAKE_PER_STATE = 25
LINKED_STATE = "linked"  # an intake item that leads an iteration: still live work, though not in OPEN_STATES
RUN_KEYS = ("run_id", "kind", "status", "intake_ref", "host", "pool", "task_type", "worktree", "branch",
            "session_id", "wait_reason", "resume_after", "error_code", "error_detail", "attempts",
            "created_at", "updated_at")
HITL_KEYS = ("id", "hitl_type", "title", "urgency", "deadline", "origin", "recommended", "choices", "created_at",
             "outcome", "gate", "hard_gate")


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def snapshot(state_root: Path | str, *, db: Any = None, project: str | None = None,
             lease_dir: Path | None = None, reader: Any = None, now: dt.datetime | None = None,
             full: bool = False) -> dict:
    """One JSON-ready view of the whole landscape. `db` is the data store (`data.Data`) or None.

    Intake counts always cover every item; the open list keeps INTAKE_PER_STATE per state unless `full`."""
    sr = Path(state_root)
    now = now or dt.datetime.now(dt.timezone.utc)
    warnings: list[str] = []

    def section(name: str, fn: Callable[[], Any], default: Any) -> Any:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - one unreadable source must not hide the others
            warnings.append(f"{name}: {type(exc).__name__}: {exc}")
            return default

    empty_intake = {"counts": {}, "open": [], "auto_declined": []}
    ap = section("autopilot", lambda: autopilot.status(sr, reader=reader, now=now), {})
    warnings.extend(ap.get("warnings") or [])
    runs = section("runs", lambda: _runs(sr), {})
    hitl_items = section("hitl", lambda: _hitl(sr), [])
    notices = section("notices", lambda: _notices(sr), [])
    # Items a run or a decision points at are always listed, so the page can draw them.
    keep = {r.get("intake_ref") for rows in runs.values() for r in rows}
    keep |= {(h.get("origin") or {}).get("ref") for h in hitl_items}
    return {
        "generated_at": _iso(now),
        "enabled": ap.get("enabled"),
        "admission": ap.get("admission"),
        "slots": ap.get("slots") or {},
        "last_tick": ap.get("last_tick"),
        "runs": runs,
        "hitl": hitl_items,
        "notices": notices,
        "intake": (section("intake", lambda: _intake(db, project, full, keep), empty_intake)
                   if db else empty_intake),
        "iterations": section("iterations", lambda: _iterations(db, project), []) if db else [],
        "session_issues": section("session_issues", lambda: stops.work_rows(sr, project=project), []),
        "worktrees": section("worktrees", lambda: worktree_bind.list_bindings(sr), []),
        "branch_sync": section("branch_sync", lambda: branch_sync.read_status(sr), None),
        "lease_dir": str(lease_dir) if lease_dir and lease_dir != sr / "runtime" / "leases" else None,
        "leases": section("leases", lambda: _leases(lease_dir), []),
        "quota": section("quota", lambda: _quota(sr, now), None),
        "archive": section("archive", lambda: callbacks_mod.list_archive(sr, limit=50), []),
        "callbacks_pending": section("callbacks_pending", lambda: _callbacks_pending(sr), {"drafts": [], "relay": []}),
        "warnings": warnings,
    }


def _callbacks_pending(sr: Path) -> dict[str, list[dict]]:
    drafts_out = [
        {
            "id": d.get("id"),
            "adapter": d.get("adapter"),
            "target_kind": d.get("target_kind"),
            "target": d.get("target"),
            "title": d.get("title"),
            "intake_id": d.get("intake_id"),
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
            "intake_id": r.get("intake_id"),
            "iteration_id": r.get("iteration_id"),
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


def _runs(sr: Path) -> dict[str, list[dict]]:
    path = default_db_path(sr)
    if not path.is_file():
        return {}
    out: dict[str, list[dict]] = {}
    for row in RunStore(path, read_only=True).list_runs(limit=autopilot.BIG):
        out.setdefault(row["status"], []).append({k: row.get(k) for k in RUN_KEYS})
    return out


def _hitl(sr: Path) -> list[dict]:
    return [{k: item.get(k) for k in HITL_KEYS} for item in hitl.list_items(sr, status="open", include_notices=False)]


def _notices(sr: Path) -> list[dict]:
    return [{k: item.get(k) for k in HITL_KEYS}
            for item in hitl.list_items(sr, status="open") if hitl.is_notice(item)]


def _intake_brief(item: dict) -> dict:
    """`intake.brief(item)` plus compact `prep` summary/confidence/digest/questions when `prep` is fresh."""
    row = intake.brief(item)
    if intake.prep_state(item) == "fresh":
        prep = item.get("prep") or {}
        compact_prep: dict[str, Any] = {
            k: prep[k] for k in ("type", "summary", "confidence", "path", "questions")
            if prep.get(k) not in (None, [], "")
        }
        digest = prep.get("digest")
        if isinstance(digest, dict):
            compact_digest = {
                k: digest[k] for k in intake.DIGEST_KEYS
                if digest.get(k) not in (None, [], "")
            }
            if compact_digest:
                compact_prep["digest"] = compact_digest
        if compact_prep:
            row["prep"] = compact_prep
    return row


def _intake(db: Any, project: str | None, full: bool, keep: set) -> dict:
    items = intake.Intake(db, project, None).all()
    counts: dict[str, int] = {}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    live = sorted((i for i in items if i["status"] in (*intake.OPEN_STATES, LINKED_STATE)), key=intake.sort_key)
    shown: list[dict] = []
    per_state: dict[str, int] = {}
    keep_refs = {k for k in keep if k}
    for item in live:
        per_state[item["status"]] = per_state.get(item["status"], 0) + 1
        keys = {item.get("_id"), item.get("_alias"), (item.get("_numbers") or {}).get("number"),
                (item.get("_numbers") or {}).get("full_number")} - {None}
        if full or per_state[item["status"]] <= INTAKE_PER_STATE or bool(keys & keep_refs):
            shown.append(item)
    shown_ids = {i["_id"] for i in shown}
    referenced = [
        _intake_brief(i) for i in items
        if i["_id"] not in shown_ids
        and bool(({i.get("_id"), i.get("_alias"), (i.get("_numbers") or {}).get("number"),
                   (i.get("_numbers") or {}).get("full_number")} - {None}) & keep_refs)
    ]
    return {"counts": counts, "open_total": len(live), "truncated": len(shown) < len(live),
            "open": [_intake_brief(i) for i in shown],
            **({"referenced": referenced} if referenced else {}),
            # Bugs declined because the autopilot could not reproduce them, newest first.
            "auto_declined": [intake.brief(i) for i in sorted(
                (i for i in items if intake.auto_declined(i)), key=lambda i: i.get("decided_at") or "", reverse=True)]}


def _iterations(db: Any, project: str | None) -> list[dict]:
    open_recs = []
    for rec in db.q(kind="iteration"):
        data = rec.get("data") or {}
        if data.get("status") in CLOSED_ITERATIONS or (project and data.get("project") not in (None, project)):
            continue
        open_recs.append(rec)
    pre_by_iter = intake.collect_pre_release_for_iterations(db, open_recs) if open_recs else {}
    out = []
    for rec in open_recs:
        data = rec.get("data") or {}
        row = {"id": rec["id"], "alias": rec.get("alias"), "number": rec.get("number"),
               "title": data.get("title"), "status": data.get("status"), "phase": data.get("phase")}
        pre = pre_by_iter.get(rec["id"])
        if pre and (pre["open_hard"] or pre["open_soft"]):
            row["pre_release"] = {
                "hard_open": len(pre["open_hard"]),
                "soft_open": len(pre["open_soft"]),
                "unconfirmed": len(pre["unconfirmed"]),
                "items": [
                    {k: i[k] for k in ("number", "full_number", "alias", "id", "title", "status", "mode",
                                       "confirmed", "trigger") if k in i}
                    for i in (*pre["open_hard"], *pre["open_soft"])
                ],
            }
        out.append(row)
    return out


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
