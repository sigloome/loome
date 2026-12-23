"""Worktree root discovery for Claude Code (D-4ce2ebca)."""

from __future__ import annotations

from pathlib import Path


def roots(home: Path | None = None) -> list[Path]:
    """Return candidate worktree root directories managed by Claude Code."""
    base = Path(home).expanduser() if home is not None else Path.home()
    return [base / ".claude" / "worktrees"]
