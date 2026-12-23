"""Worktree root discovery for Codex (D-4ce2ebca)."""

from __future__ import annotations

import os
from pathlib import Path


def roots(home: Path | None = None) -> list[Path]:
    """Return candidate worktree root directories managed by Codex."""
    if home is not None:
        return [Path(home).expanduser() / ".codex" / "worktrees"]
    codex_home = os.environ.get("CODEX_HOME", "").strip()
    base = Path(codex_home).expanduser() if codex_home else (Path.home() / ".codex")
    return [base / "worktrees"]
