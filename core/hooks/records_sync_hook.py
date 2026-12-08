#!/usr/bin/env python3
"""Stop hook: when the local record store changed since the last successful push, start a detached
`loome.py sync --records-only --debounce N` so decisions, signals, checks and intake reach the
env repo and the central repo without anyone running `loome sync`.

Why a hook: record writes happen in many commands, and an agent's own shell may be sandboxed so a
sync it starts cannot write `.git/FETCH_HEAD`. Host hooks run outside that sandbox, and the end of a
turn is a natural point to publish what the turn wrote. The debounced sync holds a lock, so
overlapping turns coalesce into one push.

Skips silently when: the host says the stop hook is already active, no user install, `"sync":
{"auto": false}` or `LOOME_RECORDS_SYNC=0`, environment `bot` (bots sync synchronously), neither
the env repo nor the central repo has an upstream, or the store is not newer than `last_push_at`.
Never blocks or fails the turn and prints nothing.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
INSTALL_ROOT = HERE.parent.parent
DEBOUNCE_SECONDS = 30


def _load_install():
    install_dir = str(INSTALL_ROOT / "install")
    if install_dir not in sys.path:
        sys.path.insert(0, install_dir)
    from loome_install import common, extensions, sync  # noqa: PLC0415
    return common, extensions, sync


def _store_mtime(db: Path) -> float:
    """Latest change to the SQLite store, including its WAL (writes land there first)."""
    best = 0.0
    for p in (db, db.with_name(db.name + "-wal")):
        try:
            best = max(best, p.stat().st_mtime)
        except OSError:
            pass
    return best


def due(user, *, common, extensions, sync) -> bool:
    if (os.environ.get("LOOME_RECORDS_SYNC") or "").strip().lower() in ("0", "false", "off", "no"):
        return False
    if not user.ledger.is_file() or not sync.settings(user.root)["auto"]:
        return False
    if (extensions.environment(user.root).get("env") or "local") == "bot":
        return False
    repos = [r for r in (sync.env_repo(user), sync.central_repo(user)) if r is not None]
    if not any(sync.upstream(r) for r in repos):
        return False
    changed = _store_mtime(common.resolve_state_root(user)[0] / "data" / "loome.db")
    last = sync.read_records_sync_state(user).get("last_push_at") or 0
    try:
        last = float(last)
    except (TypeError, ValueError):
        last = 0.0
    return changed > last


def _spawn(user, sync) -> None:
    sync.touch_pending_sync(user)
    subprocess.Popen(
        [sys.executable, "-B", str(user.root / "install" / "loome.py"), "sync", "--records-only",
         "--debounce", str(DEBOUNCE_SECONDS)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True, env=sync._clean_env(),
    )


def handle(payload: dict, *, user=None, spawn=_spawn) -> str:
    if not isinstance(payload, dict) or payload.get("stop_hook_active"):
        return "skipped"
    common, extensions, sync = _load_install()
    user = user or common.user_scope()
    if not due(user, common=common, extensions=extensions, sync=sync):
        return "skipped"
    spawn(user, sync)
    return "started"


def main() -> int:
    try:
        raw = sys.stdin.read()
        handle(json.loads(raw) if raw.strip() else {})
    except Exception:  # noqa: BLE001 - the stop hook must never block or fail a turn
        pass
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(HERE))
    import hook_timing

    sys.exit(hook_timing.run("records_sync_hook", main))
