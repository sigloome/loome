"""Worktree root discovery for Codex (D-4ce2ebca)."""

from __future__ import annotations

from pathlib import Path


def roots(home: Path | None = None) -> list[Path]:
    """Return candidate worktree root directories managed by Codex."""
    base = Path(home).expanduser() if home is not None else Path.home()
    return [base / ".codex" / "worktrees"]
