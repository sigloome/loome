"""Wake files: `<state-root>/autopilot/wake/*` tells the autopilot tick that something changed.

Writers (intake writes, run ends, `hitl answer`) drop a file; the tick consumes them. Dropping
is best effort and never raises. Standard library only.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

_SAFE = re.compile(r"[^A-Za-z0-9._-]")


def wake_dir(state_root: Path | str) -> Path:
    return Path(state_root) / "autopilot" / "wake"


def drop(state_root: Path | str | None, name: str) -> bool:
    """Create the wake file `<name>`; returns whether it was written."""
    if state_root is None:
        return False
    try:
        d = wake_dir(state_root)
        if d.parent.is_symlink() or d.is_symlink():
            return False
        d.parent.mkdir(parents=True, exist_ok=True)
        d.mkdir(exist_ok=True)
        os.chmod(d, 0o700)
        fd = os.open(str(d / (_SAFE.sub("_", name)[:80] or "wake")),
                     os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        return True
    except OSError:
        return False


def consume(state_root: Path | str) -> int:
    """Rename each wake file aside, then remove it; returns how many were consumed."""
    d = wake_dir(state_root)
    n = 0
    try:
        names = sorted(p for p in d.iterdir() if not p.name.startswith(".consumed-"))
    except OSError:
        return 0
    for p in names:
        if p.is_symlink():
            try:
                os.unlink(p)  # never follow it; just remove the link
                n += 1
            except OSError:
                pass
            continue
        if p.is_dir():
            try:
                os.rmdir(p)  # an empty directory goes; a non-empty one is left and not counted
                n += 1
            except OSError:
                pass
            continue
        if not p.is_file():
            continue
        aside = p.with_name(f".consumed-{p.name}")
        try:
            os.rename(p, aside)
            os.unlink(aside)
            n += 1
        except OSError:
            continue
    return n
