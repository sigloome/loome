"""Per-repo worktree bootstrap helper (validated shared symlinks).

Reads `delivery.repositories.<repo>.worktree_bootstrap` from project config:
- `symlinks`: list of relative paths inside the source checkout to symlink into the new worktree
  (for example `["node_modules"]`). Validated to prevent path traversal, control/newline injection,
  or `.git` tampering, and recorded in the worktree's `info/exclude` (rejecting symlinked ancestors
  and opening with `O_NOFOLLOW`) so `git status` stays clean.

Python standard library only. Platform- and tool-agnostic.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any


def _validate_rel_path(raw: Any) -> Path | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().rstrip("/")
    if not cleaned or cleaned.startswith(("/", "\\")):
        return None
    if any(ord(ch) < 32 or ch == "\x7f" for ch in cleaned):
        return None
    rel = Path(cleaned)
    if rel.is_absolute() or not rel.parts:
        return None
    if any(part in ("", ".", "..", ".git") for part in rel.parts):
        return None
    return rel


def _has_symlink_component(root: Path, target: Path) -> bool:
    """Return True if `target` or any ancestor component between `root` and `target` is a symlink."""
    try:
        rel = target.relative_to(root)
    except ValueError:
        # Linked git worktrees store info/exclude in the common git dir outside `root`.
        return any(
            os.path.islink(p)
            for p in (root / ".git", target, target.parent, target.parent.parent)
        )
    probe = root
    for part in rel.parts:
        probe = probe / part
        if os.path.islink(probe):
            return True
    return os.path.islink(target)


def _append_git_exclude(worktree: Path, rel_paths: list[str]) -> list[str]:
    warnings: list[str] = []
    if not rel_paths:
        return warnings
    try:
        proc = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
             "-C", str(worktree), "rev-parse", "--git-path", "info/exclude"],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        warnings.append(f"worktree_bootstrap: git rev-parse info/exclude failed: {exc}")
        return warnings
    if proc.returncode != 0 or not proc.stdout.strip():
        warnings.append(f"worktree_bootstrap: could not resolve info/exclude (exit {proc.returncode})")
        return warnings
    raw_excl = Path(proc.stdout.strip())
    excl_path = raw_excl if raw_excl.is_absolute() else (worktree / raw_excl)
    if _has_symlink_component(worktree, excl_path):
        warnings.append(f"worktree_bootstrap: refused symlinked info/exclude path {excl_path}")
        return warnings
    try:
        excl_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(excl_path), flags, 0o644)
        try:
            fh = os.fdopen(fd, "r+", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        with fh:
            existing = fh.read()
            lines = existing.splitlines()
            line_set = set(lines)
            added = False
            for rp in rel_paths:
                pattern = "/" + rp.replace("\\", "/").lstrip("/")
                if pattern not in line_set:
                    lines.append(pattern)
                    line_set.add(pattern)
                    added = True
            if added:
                fh.seek(0)
                fh.write("\n".join(lines) + "\n")
                fh.truncate()
    except OSError as exc:
        warnings.append(f"worktree_bootstrap: failed updating info/exclude: {exc}")
    return warnings


def apply_repo_bootstrap(
    source_repo: Path,
    worktree: Path,
    bootstrap_cfg: dict[str, Any] | None,
) -> dict[str, Any]:
    """Apply configured `worktree_bootstrap` symlinks from `source_repo` into `worktree`."""
    result: dict[str, Any] = {
        "symlinks": [],
        "warnings": [],
    }
    if not isinstance(bootstrap_cfg, dict) or not bootstrap_cfg:
        return result

    src_root = Path(source_repo).resolve()
    wt_root = Path(worktree).resolve()
    if not src_root.is_dir() or not wt_root.is_dir():
        result["warnings"].append("worktree_bootstrap skipped: missing source or worktree directory")
        return result

    raw_symlinks = bootstrap_cfg.get("symlinks")
    excluded_patterns: list[str] = []
    if isinstance(raw_symlinks, list):
        for raw_entry in raw_symlinks:
            rel = _validate_rel_path(raw_entry)
            if rel is None:
                result["warnings"].append(f"worktree_bootstrap: rejected invalid symlink path {raw_entry!r}")
                continue
            src_target = src_root / rel
            wt_dest = wt_root / rel
            try:
                src_resolved = src_target.resolve(strict=False)
                if not src_resolved.is_relative_to(src_root):
                    result["warnings"].append(f"worktree_bootstrap: source path escapes repo: {rel}")
                    continue
                dest_resolved = wt_dest.resolve(strict=False)
                if not dest_resolved.is_relative_to(wt_root):
                    result["warnings"].append(f"worktree_bootstrap: destination path escapes worktree: {rel}")
                    continue
                if _has_symlink_component(wt_root, wt_dest.parent):
                    result["warnings"].append(f"worktree_bootstrap: refused symlinked destination parent: {rel}")
                    continue
                if ".git" in dest_resolved.relative_to(wt_root).parts:
                    result["warnings"].append(f"worktree_bootstrap: destination resolves into .git: {rel}")
                    continue
            except OSError:
                result["warnings"].append(f"worktree_bootstrap: cannot validate path {rel}")
                continue
            if not src_target.exists():
                continue
            if os.path.lexists(wt_dest):
                continue
            try:
                wt_dest.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(str(src_target), str(wt_dest))
            except OSError as exc:
                result["warnings"].append(f"worktree_bootstrap: symlink failed for {rel}: {exc}")
                continue
            rel_posix = rel.as_posix()
            result["symlinks"].append(rel_posix)
            excluded_patterns.append(rel_posix)

    if excluded_patterns:
        result["warnings"].extend(_append_git_exclude(wt_root, excluded_patterns))

    return result
