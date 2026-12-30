"""Git-backed store records auto-pull with TTL throttling and optional async refresh.

Keeps the git pull-on-read policy in `adapters/git/` (alongside `store_merge.py`) so the CLI
(`core/store/loome_data.py`), workflow sync (`core/delivery-workflow/work_item_sync.py`), and
Workbench (`workbench_server.py`, `workbench render`) share one implementation without putting
git logic in core. Python standard library only.
"""

from __future__ import annotations

import math
import os
import sys
import threading
import time
from pathlib import Path

LOOME_ROOT = Path(__file__).resolve().parents[2]
SYNC_ACTIVE_ENV = "LOOME_SYNC_ACTIVE"
DEFAULT_DISABLED_VARS = ("LOOME_RECORDS_SYNC", "LOOME_WORK_ITEM_SYNC", "LOOME_INTAKE_SYNC")
DEFAULT_TTL_VARS = ("LOOME_RECORDS_PULL_TTL", "LOOME_WORK_ITEM_PULL_TTL", "LOOME_INTAKE_PULL_TTL")
_FALSE_VALUES = ("0", "false", "off", "no")
_TRUE_VALUES = ("1", "true", "on", "yes")

_async_lock = threading.Lock()
_async_in_flight = False
_async_last_error_at: float | None = None
_ASYNC_FAILURE_COOLDOWN_SEC = 30.0


def _load_install(loome_root: Path | None = None):
    root = loome_root or LOOME_ROOT
    install_dir = str(root / "install")
    if install_dir not in sys.path:
        sys.path.insert(0, install_dir)
    from loome_install import common, extensions, sync  # noqa: PLC0415
    return common, extensions, sync


def _first_env(names: tuple[str, ...]) -> str | None:
    for name in names:
        val = os.environ.get(name)
        if val is not None and val.strip() != "":
            return val.strip()
    return None


def _sync_disabled_by_env(env_vars: tuple[str, ...] = DEFAULT_DISABLED_VARS) -> bool:
    val = (_first_env(env_vars) or "").lower()
    return val in _FALSE_VALUES


def resolve_context(
    db_arg: str | None = None,
    *,
    loome_root: Path | None = None,
    require_flag: str = "auto",
    warn_prefix: str = "records pull skipped",
    env_vars: tuple[str, ...] = DEFAULT_DISABLED_VARS,
) -> tuple[tuple | None, list[str]]:
    """Return ((user_scope, env_name, sync_cfg, repos, sync_mod), warnings).

    Returns (None, warnings) when:
    - inside an active `loome sync` subprocess (`LOOME_SYNC_ACTIVE=1`),
    - disabled by environment variable,
    - no user install or no env/central repo exists,
    - the effective store (`--db`, `LOOME_DATA_DB`, or active install default) is not the
      user install's default store (protecting repo-scope installs and isolated tests).
    """
    if os.environ.get(SYNC_ACTIVE_ENV) == "1":
        return None, []
    if _sync_disabled_by_env(env_vars):
        return None, []
    try:
        common, extensions, sync = _load_install(loome_root)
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
        return None, [f"{warn_prefix}: {exc}"]
    if effective_db != default_db:
        return None, []
    cfg = sync.settings(user.root)
    forced = (_first_env(env_vars) or "").lower() in _TRUE_VALUES
    if not cfg.get(require_flag, True) and not forced:
        return None, []
    env_name = extensions.environment(user.root).get("env") or "local"
    person = sync.env_repo(user)
    central = None if env_name == "bot" else sync.central_repo(user)
    repos = [r for r in (person, central) if r is not None]
    if not repos:
        return None, []
    return (user, env_name, cfg, repos, sync), []


def effective_ttl(cfg: dict, env_vars: tuple[str, ...] = DEFAULT_TTL_VARS) -> float:
    raw = _first_env(env_vars)
    if raw is not None:
        try:
            value = float(raw)
            if math.isfinite(value) and value >= 0:
                return value
        except ValueError:
            pass
    return float(cfg["pull_ttl_seconds"])


def pull_if_stale(
    db_arg: str | None = None,
    *,
    loome_root: Path | None = None,
    require_flag: str = "auto",
    warn_prefix: str = "records pull skipped",
    env_vars: tuple[str, ...] = DEFAULT_DISABLED_VARS,
    ttl_vars: tuple[str, ...] = DEFAULT_TTL_VARS,
    skip_bot: bool = True,
) -> tuple[bool, list[str]]:
    """Pull remote user/central records into local DB when stale. Returns (pulled, warnings)."""
    ctx, ctx_warn = resolve_context(
        db_arg,
        loome_root=loome_root,
        require_flag=require_flag,
        warn_prefix=warn_prefix,
        env_vars=env_vars,
    )
    if ctx is None:
        return False, ctx_warn
    user, env_name, cfg, repos, sync = ctx
    if skip_bot and env_name == "bot":
        return False, ctx_warn
    ttl = effective_ttl(cfg, env_vars=ttl_vars)
    if ttl > 0:
        state = sync.read_records_sync_state(user)
        now_ts = time.time()
        last_pull = state.get("last_pull_at")
        if (
            isinstance(last_pull, (int, float))
            and not isinstance(last_pull, bool)
            and math.isfinite(last_pull)
            and (now_ts - float(last_pull)) < ttl
        ):
            return False, ctx_warn
        last_attempt = state.get("last_pull_attempt_at")
        if (
            state.get("last_error")
            and isinstance(last_attempt, (int, float))
            and not isinstance(last_attempt, bool)
            and math.isfinite(last_attempt)
            and (now_ts - float(last_attempt)) < min(ttl, 60.0)
        ):
            return False, ctx_warn + [f"{warn_prefix}: recent pull failed ({state['last_error']})"]
    if not any(sync.upstream(r) for r in repos):
        return False, ctx_warn
    try:
        res = sync.records_sync(user, pull_only=True)
    except Exception as exc:  # noqa: BLE001 - read path must degrade gracefully offline/on error
        try:
            if callable(getattr(sync, "write_records_sync_state", None)):
                sync.write_records_sync_state(
                    user, last_pull_attempt_at=time.time(), last_error=f"{type(exc).__name__}: {exc}",
                )
        except Exception:  # noqa: BLE001
            pass
        return False, ctx_warn + [f"{warn_prefix}: {type(exc).__name__}: {exc}"]
    if res.get("problems"):
        try:
            if callable(getattr(sync, "write_records_sync_state", None)):
                sync.write_records_sync_state(user, last_pull_attempt_at=time.time())
        except Exception:  # noqa: BLE001
            pass
    warnings = ctx_warn + list(res["problems"]) + list(res["needs"])
    return bool(res["pulled"]), warnings


def pull_if_stale_async(
    db_arg: str | None = None,
    *,
    loome_root: Path | None = None,
    require_flag: str = "auto",
    warn_prefix: str = "records pull skipped",
    env_vars: tuple[str, ...] = DEFAULT_DISABLED_VARS,
    ttl_vars: tuple[str, ...] = DEFAULT_TTL_VARS,
    skip_bot: bool = True,
) -> bool:
    """Start a non-blocking TTL-throttled pull in a daemon thread.

    Returns True when a refresh thread was launched, False when skipped (already running,
    disabled, no upstream repo, or still within TTL).
    """
    global _async_in_flight, _async_last_error_at
    with _async_lock:
        if _async_in_flight:
            return False
        if _async_last_error_at is not None and (time.monotonic() - _async_last_error_at) < _ASYNC_FAILURE_COOLDOWN_SEC:
            return False
        ctx, _ctx_warn = resolve_context(
            db_arg,
            loome_root=loome_root,
            require_flag=require_flag,
            warn_prefix=warn_prefix,
            env_vars=env_vars,
        )
        if ctx is None:
            return False
        user, env_name, cfg, repos, sync = ctx
        if skip_bot and env_name == "bot":
            return False
        ttl = effective_ttl(cfg, env_vars=ttl_vars)
        if ttl > 0:
            state = sync.read_records_sync_state(user)
            last_pull = state.get("last_pull_at")
            if (
            isinstance(last_pull, (int, float))
            and not isinstance(last_pull, bool)
            and math.isfinite(last_pull)
            and (time.time() - float(last_pull)) < ttl
        ):
                return False
        if not any(sync.upstream(r) for r in repos):
            return False
        _async_in_flight = True

    def _run() -> None:
        global _async_in_flight, _async_last_error_at
        try:
            res = sync.records_sync(user, pull_only=True)
            err_parts = list(res.get("problems") or []) + list(res.get("needs") or [])
            with _async_lock:
                _async_last_error_at = time.monotonic() if err_parts else None
        except Exception:  # noqa: BLE001 - background refresh must never crash the server
            with _async_lock:
                _async_last_error_at = time.monotonic()
        finally:
            with _async_lock:
                _async_in_flight = False

    thread = threading.Thread(target=_run, name="loome-records-pull", daemon=True)
    try:
        thread.start()
    except Exception:
        with _async_lock:
            _async_in_flight = False
        raise
    return True
