"""Run slots: a bounded number of running runs per kind (standard library only).

There is no lease queue and no counter file. A slot is held by a run whose status
is `running`, and is released when the run leaves `running`.

Lock order: take the scheduling lock (`scheduling/.lock`) first, then `slots.lock`
(next to the database). `slots.lock` is held only for the count check and the single
write inside `claim`'s `fn`; never hold it while an agent process runs.
"""

from __future__ import annotations

import fcntl
import os
from contextlib import contextmanager
from typing import Any, Callable, TypeVar

from .run_store import RunStore

LOCK_NAME = "slots.lock"
T = TypeVar("T")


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


def claim(store: RunStore, kind: str, limit: int, fn: Callable[[], T]) -> T | None:
    """Run `fn()` under the slots lock if fewer than `limit` runs of `kind` are running.

    `fn` must take the slot itself with one conditional write (for example
    `store.transition(...)` or `store.claim_resume(...)`) and return quickly. Returns
    fn's result, or None when the limit is reached (fn is not called).
    """
    if limit <= 0:
        return None
    with _slots_lock(store):
        if store.count(kind, "running") >= limit:
            return None
        return fn()


def acquire(store: RunStore, run_id: str, kind: str, limit: int, **fields: Any) -> bool:
    """Move a queued run of `kind` to running if a slot is free; extra fields go in the same update."""
    return bool(claim(store, kind, limit,
                      lambda: store.transition(run_id, ["queued"], "running", kind=kind, **fields)))
