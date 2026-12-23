#!/usr/bin/env python3
"""Stop hook: when the local record store changed since the last successful push, start a detached
`loome.py sync --records-only --debounce N --restore-person` so decisions, signals, checks and work items reach the
env repo and the central repo without anyone running `loome sync`.

Why a hook: record writes happen in many commands, and an agent's own shell may be sandboxed so a
sync it starts cannot write `.git/FETCH_HEAD`. Host hooks run outside that sandbox, and the end of a
turn is a natural point to publish what the turn wrote. The debounced sync holds a lock, so
overlapping turns coalesce into one push.

Skips silently when: the host says the stop hook is already active, no user install, `"sync":
{"auto": false}` or `{"push": false}` or `LOOME_RECORDS_SYNC=0`, environment `bot` (bots sync synchronously), neither
the env repo nor the central repo has an upstream, or the store is not newer than both `last_push_at` and the hook's own last start
(`records-sync-hook.json`), so a failing sync is retried only after a new write.
Never blocks or fails the turn and prints nothing.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
INSTALL_ROOT = HERE.parent.parent
DEBOUNCE_SECONDS = 30
STAMP_NAME = "records-sync-hook.json"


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
    if not user.ledger.is_file():
        return False
    cfg = sync.settings(user.root)
    if not cfg["auto"] or not cfg["push"]:
        return False
    if (extensions.environment(user.root).get("env") or "local") == "bot":
        return False
    repos = [r for r in (sync.env_repo(user), sync.central_repo(user)) if r is not None]
    if not any(sync.upstream(r) for r in repos):
        return False
    state_root = common.resolve_state_root(user)[0]
    changed = _store_mtime(state_root / "data" / "loome.db")
    # A failing sync is retried only after a new write, not on every turn.
    marks = [sync.read_records_sync_state(user).get("last_push_at"), _read_stamp(state_root)]
    last = 0.0
    for m in marks:
        try:
            last = max(last, float(m or 0))
        except (TypeError, ValueError):
            pass
    return changed > last


def _stamp_path(state_root: Path) -> Path:
    return state_root / STAMP_NAME


def _read_stamp(state_root: Path):
    try:
        return json.loads(_stamp_path(state_root).read_text(encoding="utf-8")).get("spawned_at")
    except (OSError, ValueError, AttributeError):
        return None


def _spawn(user, sync) -> None:
    sync.touch_pending_sync(user)
    subprocess.Popen(
        [sys.executable, "-B", str(user.root / "install" / "loome.py"), "sync", "--records-only",
         "--debounce", str(DEBOUNCE_SECONDS), "--restore-person"],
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
    stamp = _stamp_path(common.resolve_state_root(user)[0])
    stamp.write_text(json.dumps({"spawned_at": time.time()}) + "\n", encoding="utf-8")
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
