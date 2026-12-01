"""Cross-machine intake sync orchestration: TTL pre-pull, debounced/immediate push, and optimistic start claim.

Uses `install/loome_install/sync.py`'s `--records-only` mode (git pull --rebase + loome-data
merge-driver on the env repo's `records.loome.jsonl`) under a process-level file lock.
Python standard library only.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]

from data import DataError, label  # noqa: E402
import intake as intake_mod  # noqa: E402


def _load_install():
    install_dir = str(LOOME_ROOT / "install")
    if install_dir not in sys.path:
        sys.path.insert(0, install_dir)
    from loome_install import common, extensions, sync  # noqa: PLC0415
    return common, extensions, sync


def _sync_disabled_by_env() -> bool:
    val = (os.environ.get("LOOME_INTAKE_SYNC") or "").strip().lower()
    return val in ("0", "false", "off", "no")


def resolve_context(db_arg: str | None) -> tuple[tuple | None, list[str]]:
    """Return ((user_scope, env_name, sync_cfg, env_repo_path, sync_mod), warnings).

    Returns (None, warnings) when disabled, when no user install or env repo exists, or when
    the effective store (from `--db`, `LOOME_DATA_DB`, or `common.active_scope(Path.cwd())`)
    is not the active user install's default store (protecting repo-scope installs and isolated
    tests from touching the user's env repo).
    """
    if _sync_disabled_by_env():
        return None, []
    try:
        common, extensions, sync = _load_install()
    except ImportError:
        return None, []
    user = common.user_scope()
    if not user.ledger.is_file():
        return None, []
    try:
        default_db = (common.resolve_state_root(user)[0] / "data" / "loome.db").resolve()
        raw_db = db_arg or os.environ.get("LOOME_DATA_DB")
        if raw_db:
            effective_db = Path(raw_db).expanduser().resolve()
        else:
            active = common.active_scope(Path.cwd())
            if active is None:
                return None, []
            effective_db = (common.resolve_state_root(active)[0] / "data" / "loome.db").resolve()
    except common.LoomeError as exc:
        return None, [f"intake sync skipped: {exc}"]
    if effective_db != default_db:
        return None, []
    cfg = sync.settings(user.root)
    forced = (os.environ.get("LOOME_INTAKE_SYNC") or "").strip().lower() in ("1", "true", "on", "yes")
    if not cfg["intake_auto"] and not forced:
        return None, []
    person = sync.env_repo(user)
    if person is None:
        return None, []
    env_name = extensions.environment(user.root).get("env") or "local"
    return (user, env_name, cfg, person, sync), []


def _effective_ttl(cfg: dict) -> float:
    env_val = os.environ.get("LOOME_INTAKE_PULL_TTL")
    if env_val is not None:
        try:
            v = float(env_val)
            if v >= 0:
                return v
        except ValueError:
            pass
    return float(cfg["pull_ttl_seconds"])


def pull_if_stale(db_arg: str | None) -> tuple[bool, list[str]]:
    """Pull remote user records into local DB when stale. Returns (pulled, warnings)."""
    ctx, ctx_warn = resolve_context(db_arg)
    if ctx is None:
        return False, ctx_warn
    user, _env_name, cfg, person, sync = ctx
    if not sync.upstream(person):
        return False, ctx_warn
    eff_ttl = _effective_ttl(cfg)
    if eff_ttl > 0:
        state = sync.read_records_sync_state(user)
        last_pull = state.get("last_pull_at")
        if isinstance(last_pull, (int, float)) and (time.time() - float(last_pull)) < eff_ttl:
            return False, ctx_warn
    res = sync.records_sync(user, pull_only=True)
    warnings = ctx_warn + list(res["problems"]) + list(res["needs"])
    return bool(res["pulled"]), warnings


def conflict_warnings(db) -> list[str]:
    """Surface unresolved intake merge conflicts at read time."""
    all_conflicts = db.conflicts()
    intake_conflicts = [c for c in all_conflicts if str(c.get("id", "")).startswith("in-")]
    if not intake_conflicts:
        return []
    names = ", ".join(label(c) for c in intake_conflicts[:5])
    if len(intake_conflicts) > 5:
        names += f", … (+{len(intake_conflicts) - 5})"
    return [
        f"{len(intake_conflicts)} intake record(s) have unresolved merge conflicts ({names}); "
        "settle with `loome data conflicts` and `loome data resolve`"
    ]


def after_write(db_arg: str | None, *, raw_telemetry: bool = False) -> list[str]:
    """Sync user records after a local intake mutation.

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
        return ctx_warn + [f"background intake sync could not start: {exc}"]
    return ctx_warn


def _find_linked_conflict(conflicts: list[dict], intake_id: str) -> dict | None:
    """Return a remote conflicting version for `intake_id` whose status is `linked`, if any."""
    for c in conflicts:
        if c.get("id") != intake_id:
            continue
        theirs_data = (c.get("theirs") or {}).get("data") or {}
        if theirs_data.get("status") == "linked":
            return theirs_data
    return None


def claim_start(q: intake_mod.Intake, a, workdir_root: Path | None, root: Path | None,
                db_arg: str | None) -> tuple[dict, list[str]]:
    """Optimistic multi-machine claim for `intake start`: live pull -> start -> live push.

    If another machine already linked the item (detected on pre-pull, on pre-pull conflict,
    or during push race), rolls back any local orphan claim in favor of remote and raises
    IntakeError(code="claimed") with `next_item` so the caller can pick the next ready task.
    """
    ctx, ctx_warn = resolve_context(db_arg)
    if ctx is None:
        return q.start(a, workdir_root, root), ctx_warn
    user, _env_name, cfg, person, sync = ctx
    if not sync.upstream(person):
        return q.start(a, workdir_root, root), ctx_warn

    warnings: list[str] = list(ctx_warn)
    pre_status = None
    try:
        pre_item, _ = q.load(a.id)
        pre_status = pre_item["status"]
    except (intake_mod.IntakeError, DataError):
        pre_status = None

    # 1. Live pre-pull to check if another machine already claimed it.
    pre_res = sync.records_sync(user, pull_only=True)
    if pre_res["problems"]:
        warnings.extend(pre_res["problems"])
        # Offline / pull failed: allow local start with warning so offline work is not blocked.
        return q.start(a, workdir_root, root), warnings

    # Re-read after pre-pull: check both fast-forwarded `linked` and conflicting remote `linked`.
    try:
        post_item, _ = q.load(a.id)
    except (intake_mod.IntakeError, DataError):
        post_item = None
    if post_item is not None:
        post_ident = intake_mod.ident(post_item)
        if post_item["status"] == "linked" and pre_status in (None, "accepted"):
            next_item = q.next()
            work_items = post_item.get("work_items") or []
            raise intake_mod.IntakeError(
                f"{label(post_ident)} was already claimed remotely (linked to {', '.join(work_items) or 'an iteration'})",
                code="claimed",
                extra={"claimed": True, "item": post_ident, "claimed_work_items": work_items, "next_item": next_item},
            )
        linked_theirs = _find_linked_conflict(q.data.conflicts(), post_item["_id"])
        if linked_theirs is not None:
            cleanup_warnings: list[str] = []
            try:
                q.data.resolve(post_item["_id"], data=linked_theirs)
            except DataError as exc:
                cleanup_warnings.append(f"failed to resolve pre-pull conflict: {exc}")
            if cfg["push"]:
                c_res = sync.records_sync(user, pull_only=False, no_push=False)
                cleanup_warnings.extend(c_res["problems"] + c_res["needs"])
            next_item = q.next()
            work_items = linked_theirs.get("work_items") or []
            extra = {"claimed": True, "item": post_ident, "claimed_work_items": work_items, "next_item": next_item}
            if cleanup_warnings:
                extra["cleanup_warnings"] = cleanup_warnings
            raise intake_mod.IntakeError(
                f"{label(post_ident)} was already claimed remotely (conflict with local edit)",
                code="claimed",
                extra=extra,
            )
    if pre_res["needs"]:
        warnings.extend(pre_res["needs"])

    # 2. Local start (creates iteration or links existing one, links led_to, transitions intake -> linked).
    existing_it_had_source = False
    if a.iteration:
        try:
            existing_it = q.data.get(a.iteration)
            if post_item is not None:
                existing_it_had_source = post_item["_id"] in (existing_it.get("data") or {}).get("sources", [])
        except DataError:
            pass
    out = q.start(a, workdir_root, root)
    if not cfg["push"]:
        return out, warnings

    # 3. Live synchronous push to win the claim on the shared remote.
    push_res = sync.records_sync(user, pull_only=False, no_push=False)
    if push_res["pushed"]:
        out["claim"] = {"pushed": True}
        return out, warnings

    if push_res["race_conflict"] or push_res["conflicts"] > 0:
        intake_id = out["id"]
        linked_theirs = _find_linked_conflict(q.data.conflicts(), intake_id)
        if linked_theirs is not None:
            cleanup_warnings = []
            try:
                q.data.resolve(intake_id, data=linked_theirs)
            except DataError as exc:
                cleanup_warnings.append(f"failed to resolve intake conflict: {exc}")
            local_it_id = (out.get("iteration") or {}).get("id")
            if local_it_id:
                try:
                    q.data.unlink(intake_id, "led_to", local_it_id)
                except DataError as exc:
                    cleanup_warnings.append(f"failed to unlink led_to {local_it_id}: {exc}")
                if a.key:
                    try:
                        q.data.update(local_it_id, {
                            "status": "cancelled",
                            "cancel_reason": "lost optimistic intake claim race",
                        })
                    except DataError as exc:
                        cleanup_warnings.append(f"failed to cancel orphan iteration {local_it_id}: {exc}")
                elif a.iteration and not existing_it_had_source:
                    try:
                        cur_it = q.data.get(local_it_id)
                        sources = [s for s in (cur_it.get("data") or {}).get("sources", []) if s != intake_id]
                        q.data.update(local_it_id, {"sources": sources}, expect_rev=cur_it["rev"])
                    except DataError as exc:
                        cleanup_warnings.append(f"failed to remove source from {local_it_id}: {exc}")
            # Re-export cleanly and push resolved merge state so neither machine carries an open conflict.
            c_res = sync.records_sync(user, pull_only=False, no_push=False)
            cleanup_warnings.extend(c_res["problems"] + c_res["needs"])
            next_item = q.next()
            item_ident = {k: out[k] for k in ("number", "full_number", "id", "alias") if k in out}
            extra = {
                "claimed": True,
                "item": item_ident,
                "claimed_work_items": linked_theirs.get("work_items") or [],
                "next_item": next_item,
            }
            if cleanup_warnings:
                extra["cleanup_warnings"] = cleanup_warnings
            raise intake_mod.IntakeError(
                f"{label(item_ident)} lost optimistic claim race to another machine",
                code="claimed",
                extra=extra,
            )

    warnings.extend(push_res["problems"])
    warnings.extend(push_res["needs"])
    out["claim"] = {"pushed": False}
    return out, warnings
