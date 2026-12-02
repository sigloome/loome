"""Run slots: a bounded number of running runs per kind (standard library only).

There is no lease queue and no counter file. A slot is held by a run whose status
is `running`, and is released when the run leaves `running`. `acquire` makes the
check-then-take atomic across processes with an exclusive flock.
"""

from __future__ import annotations

import fcntl
import os
from contextlib import contextmanager
from typing import Any

from .run_store import RunStore

LOCK_NAME = "slots.lock"


@contextmanager
def _slots_lock(store: RunStore):
    path = store.db_path.parent / LOCK_NAME
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def acquire(store: RunStore, run_id: str, kind: str, limit: int, **fields: Any) -> bool:
    """Move a queued run to running if fewer than `limit` runs of `kind` are running.

    Extra fields (pid, worktree, ...) are written in the same update. Returns False
    when the limit is reached or the run is no longer queued.
    """
    if limit <= 0:
        return False
    with _slots_lock(store):
        if store.count(kind, "running") >= limit:
            return False
        return store.transition(run_id, ["queued"], "running", **fields)
