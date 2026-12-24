"""Cross-machine work-item sync orchestration: TTL pre-pull, debounced/immediate push, and optimistic start claim.

Uses `install/loome_install/sync.py`'s `--records-only` mode (git pull --rebase + loome-data
merge-driver on the env repo's `records.loome.jsonl`) under a process-level file lock.
Python standard library only.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]

from data import Data, DataError, label  # noqa: E402
import work_items as work_items_mod  # noqa: E402

_WI_ENV_VARS = ("LOOME_RECORDS_SYNC", "LOOME_WORK_ITEM_SYNC", "LOOME_INTAKE_SYNC")
_WI_TTL_VARS = ("LOOME_RECORDS_PULL_TTL", "LOOME_WORK_ITEM_PULL_TTL", "LOOME_INTAKE_PULL_TTL")
_RECORDS_PULL_LOCK = threading.Lock()
_RECORDS_PULL_MOD = None


def load_records_pull():
    """Load and cache `adapters/git/records_pull.py` in a thread-safe manner."""
    global _RECORDS_PULL_MOD
    if _RECORDS_PULL_MOD is not None:
        return _RECORDS_PULL_MOD
    with _RECORDS_PULL_LOCK:
        if _RECORDS_PULL_MOD is not None:
            return _RECORDS_PULL_MOD
        path = LOOME_ROOT / "adapters" / "git" / "records_pull.py"
        if not path.is_file():
            return None
        spec = importlib.util.spec_from_file_location("loome_git_records_pull", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _RECORDS_PULL_MOD = mod
        return mod


def resolve_context(db_arg: str | None) -> tuple[tuple | None, list[str]]:
    """Return ((user_scope, env_name, sync_cfg, env_or_central_repo_path, sync_mod), warnings).

    The 4th tuple item falls back to `repos[0]` (the central repo) when `env_repo` is absent.
    Delegates to `adapters/git/records_pull.py` while keeping the historical 5-tuple shape
    and `work-item sync skipped` warning prefix for callers and tests.
    """
    mod = load_records_pull()
    if mod is None:
        return None, []
    ctx, warnings = mod.resolve_context(
        db_arg,
        loome_root=LOOME_ROOT,
        require_flag="intake_auto",
        warn_prefix="work-item sync skipped",
        env_vars=_WI_ENV_VARS,
    )
    if ctx is None:
        return None, warnings
    user, env_name, cfg, repos, sync = ctx
    person = sync.env_repo(user) or repos[0]
    return (user, env_name, cfg, person, sync), warnings


def _effective_ttl(cfg: dict) -> float:
    mod = load_records_pull()
    if mod is None:
        return float(cfg["pull_ttl_seconds"])
    return mod.effective_ttl(cfg, env_vars=_WI_TTL_VARS)


def pull_if_stale(db_arg: str | None) -> tuple[bool, list[str]]:
    """Pull remote user/central records into local DB when stale. Returns (pulled, warnings)."""
    mod = load_records_pull()
    if mod is None:
        return False, []
    return mod.pull_if_stale(
        db_arg,
        loome_root=LOOME_ROOT,
        require_flag="intake_auto",
        warn_prefix="work-item sync skipped",
        env_vars=_WI_ENV_VARS,
        ttl_vars=_WI_TTL_VARS,
        skip_bot=False,
    )


def conflict_warnings(db) -> list[str]:
    """Surface unresolved work_item / feedback merge conflicts at read time."""
    all_conflicts = db.conflicts()
    wi_conflicts = [
        c for c in all_conflicts
        if str(c.get("id", "")).startswith(("wi-", "fb-"))
    ]
    if not wi_conflicts:
        return []
    names = ", ".join(label(c) for c in wi_conflicts[:5])
    if len(wi_conflicts) > 5:
        names += f", … (+{len(wi_conflicts) - 5})"
    return [
        f"{len(wi_conflicts)} work_item/feedback record(s) have unresolved merge conflicts ({names}); "
        "settle with `loome data conflicts` and `loome data resolve`"
    ]


def after_write(db_arg: str | None, *, raw_telemetry: bool = False) -> list[str]:
    """Sync user records after a local work_item mutation.

    - Raw telemetry writes stay local and trigger no sync.
    - `bot` environment (or debounce=0) pushes synchronously so callers see synced state.
    - `local` / `cloud` spawn a detached debounced background worker so CLI writes stay fast and offline-safe.
    """
    if raw_telemetry:
        return []
    ctx, ctx_warn = resolve_context(db_arg)
    if ctx is None:
        return ctx_warn
    user, env_name, cfg, person, sync = ctx
    if not sync.upstream(person):
        return ctx_warn
    delay = float(cfg["push_debounce_seconds"])
    if env_name == "bot" or delay <= 0:
        res = sync.records_sync(user, pull_only=False, no_push=False)
        return ctx_warn + list(res["problems"]) + list(res["needs"])
    sync.touch_pending_sync(user)
    loome_cli = user.root / "install" / "loome.py"
    if not loome_cli.is_file():
        return ctx_warn
    try:
        subprocess.Popen(
            [sys.executable, "-B", str(loome_cli), "sync", "--records-only", "--debounce", f"{delay:g}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=sync._clean_env(),
        )
    except OSError as exc:
        return ctx_warn + [f"background work-item sync could not start: {exc}"]
    return ctx_warn


def _find_claimed_conflict(conflicts: list[dict], wi_id: str) -> dict | None:
    """Return a remote conflicting version for `wi_id` whose status is `in_progress`, if any."""
    for c in conflicts:
        if c.get("id") != wi_id:
            continue
        theirs_data = (c.get("theirs") or {}).get("data") or {}
        if theirs_data.get("status") == "in_progress":
            return theirs_data
    return None


def claim_start(q: work_items_mod.WorkItems, a, workdir_root: Path | None, root: Path | None,
                db_arg: str | None) -> tuple[dict, list[str]]:
    """Optimistic multi-machine claim for `work-item start`: live pull -> start -> live push.

    If another machine already started the item (detected on pre-pull, on pre-pull conflict,
    or during push race), rolls back any local orphan claim in favor of remote and raises
    WorkItemError(code="claimed") with `next_item` so the caller can pick the next ready task.
    """
    ctx, ctx_warn = resolve_context(db_arg)
    if ctx is None:
        return q.start(a, workdir_root, root), ctx_warn
    user, _env_name, cfg, person, sync = ctx
    if not sync.upstream(person):
        return q.start(a, workdir_root, root), ctx_warn

    warnings: list[str] = list(ctx_warn)
    pre_status = None
    pre_q = work_items_mod.WorkItems(
        Data(q.data.db, no_sync=True), q.project, q.rules, delivery_cfg=q.delivery_cfg,
    ) if isinstance(q.data, Data) else q
    try:
        pre_item, _ = pre_q.load(a.id)
        pre_status = pre_item["status"]
    except (work_items_mod.WorkItemError, DataError):
        pre_status = None

    # 1. Live pre-pull to check if another machine already claimed it.
    pre_res = sync.records_sync(user, pull_only=True)
    if pre_res["problems"]:
        warnings.extend(pre_res["problems"])
        # Offline / pull failed: allow local start with warning so offline work is not blocked.
        return q.start(a, workdir_root, root), warnings

    # Re-read after pre-pull: check both fast-forwarded `in_progress` and conflicting remote `in_progress`.
    try:
        post_item, _ = q.load(a.id)
    except (work_items_mod.WorkItemError, DataError):
        post_item = None
    if post_item is not None:
        post_ident = work_items_mod.ident(post_item)
        if post_item["status"] == "in_progress" and pre_status in (None, "ready"):
            next_item = q.next()
            parent_ref = post_item.get("parent")
            raise work_items_mod.WorkItemError(
                f"{label(post_ident)} was already claimed remotely (status=in_progress)",
                code="claimed",
                extra={"claimed": True, "item": post_ident,
                       **({"parent": parent_ref} if parent_ref else {}),
                       "next_item": next_item},
            )
        claimed_theirs = _find_claimed_conflict(q.data.conflicts(), post_item["_id"])
        if claimed_theirs is not None:
            cleanup_warnings: list[str] = []
            try:
                q.data.resolve(post_item["_id"], data=claimed_theirs)
            except DataError as exc:
                cleanup_warnings.append(f"failed to resolve pre-pull conflict: {exc}")
            if cfg["push"]:
                c_res = sync.records_sync(user, pull_only=False, no_push=False)
                cleanup_warnings.extend(c_res["problems"] + c_res["needs"])
            next_item = q.next()
            extra = {"claimed": True, "item": post_ident, "next_item": next_item}
            if cleanup_warnings:
                extra["cleanup_warnings"] = cleanup_warnings
            raise work_items_mod.WorkItemError(
                f"{label(post_ident)} was already claimed remotely (conflict with local edit)",
                code="claimed",
                extra=extra,
            )
    if pre_res["needs"]:
        warnings.extend(pre_res["needs"])

    # 2. Local start (promotes work_item -> shared/in_progress or creates child under --parent).
    out = q.start(a, workdir_root, root)
    if not cfg["push"]:
        return out, warnings

    # 3. Live synchronous push to win the claim on the shared remote.
    push_res = sync.records_sync(user, pull_only=False, no_push=False)
    if push_res["race_conflict"] or push_res["conflicts"] > 0:
        wi_id = out["id"]
        claimed_theirs = _find_claimed_conflict(q.data.conflicts(), wi_id)
        if claimed_theirs is not None:
            cleanup_warnings = []
            try:
                q.data.resolve(wi_id, data=claimed_theirs)
            except DataError as exc:
                cleanup_warnings.append(f"failed to resolve work_item conflict: {exc}")
            child_id = (out.get("child") or {}).get("id")
            if child_id:
                try:
                    q.data.update(child_id, {
                        "status": "cancelled",
                        "cancel_reason": "lost optimistic work-item claim race",
                    })
                except DataError as exc:
                    cleanup_warnings.append(f"failed to cancel orphan child work_item {child_id}: {exc}")
            c_res = sync.records_sync(user, pull_only=False, no_push=False)
            cleanup_warnings.extend(c_res["problems"] + c_res["needs"])
            next_item = q.next()
            item_ident = {k: out[k] for k in ("number", "full_number", "id", "alias") if k in out}
            extra = {
                "claimed": True,
                "item": item_ident,
                "next_item": next_item,
            }
            if cleanup_warnings:
                extra["cleanup_warnings"] = cleanup_warnings
            raise work_items_mod.WorkItemError(
                f"{label(item_ident)} lost optimistic claim race to another machine",
                code="claimed",
                extra=extra,
            )

    if push_res["pushed"] and not push_res["problems"]:
        out["claim"] = {"pushed": True}
        return out, warnings

    warnings.extend(push_res["problems"])
    warnings.extend(push_res["needs"])
    out["claim"] = {"pushed": False}
    return out, warnings
