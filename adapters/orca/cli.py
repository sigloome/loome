"""Shared Orca CLI resolution and worktree selector helpers (standard library only)."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

SELECTOR_PREFIXES = ("identity:", "id:", "folder:", "name:", "branch:", "issue:", "path:")


def resolve_orca_bin(orca_bin: str | Path | None = None) -> str | None:
    """Resolve the Orca CLI binary path from explicit override, $ORCA_BIN, or PATH."""
    if orca_bin is not None:
        raw = str(orca_bin).strip()
        if not raw:
            return None
        path = Path(raw)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return shutil.which(raw)
    env_bin = os.environ.get("ORCA_BIN", "").strip()
    if env_bin:
        path = Path(env_bin)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return shutil.which(env_bin)
    return shutil.which("orca")


def is_available(orca_bin: str | Path | None = None) -> bool:
    """True when an executable Orca CLI binary is reachable."""
    return resolve_orca_bin(orca_bin) is not None
