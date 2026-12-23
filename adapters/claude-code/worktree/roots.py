"""Worktree root discovery for Claude Code (D-4ce2ebca)."""

from __future__ import annotations

import os
from pathlib import Path


def roots(home: Path | None = None) -> list[Path]:
    """Return candidate worktree root directories managed by Claude Code."""
    if home is not None:
        return [Path(home).expanduser() / ".claude" / "worktrees"]
    cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    base = Path(cfg_dir).expanduser() if cfg_dir else (Path.home() / ".claude")
    return [base / "worktrees"]
