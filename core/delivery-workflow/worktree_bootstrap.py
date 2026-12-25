"""Per-repo worktree bootstrap helper (shared symlinks and optional setup commands).

Reads `delivery.repositories.<repo>.worktree_bootstrap` from project config:
- `symlinks`: list of relative paths inside the source checkout to symlink into the new worktree
  (for example `["node_modules"]`). Validated to prevent path traversal or `.git` tampering, and
  recorded in the worktree's `info/exclude` so `git status` stays clean.
- `commands`: optional list of argv lists (or shell command strings) executed in the worktree
  after symlinks are created, with a bounded timeout.
- `env`: optional mapping of extra environment variables for bootstrap commands.
- `timeout`: optional per-command timeout in seconds (default 120).

Python standard library only. Platform- and tool-agnostic.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 600


def _validate_rel_path(raw: Any) -> Path | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().rstrip("/")
    if not cleaned or "\0" in cleaned or cleaned.startswith(("/", "\\")):
        return None
    rel = Path(cleaned)
    if rel.is_absolute() or not rel.parts:
        return None
    if any(part in ("", ".", "..", ".git") for part in rel.parts):
        return None
    return rel


def _append_git_exclude(worktree: Path, rel_paths: list[str]) -> None:
    if not rel_paths:
        return
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "--git-path", "info/exclude"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return
    if proc.returncode != 0 or not proc.stdout.strip():
        return
    raw_excl = Path(proc.stdout.strip())
    excl_path = raw_excl if raw_excl.is_absolute() else (worktree / raw_excl)
    try:
        excl_path.parent.mkdir(parents=True, exist_ok=True)
        existing = excl_path.read_text(encoding="utf-8") if excl_path.is_file() else ""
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
            excl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        return


def _resolve_timeout(cfg: dict[str, Any]) -> int:
    raw = cfg.get("timeout")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return min(int(raw), MAX_TIMEOUT_S)
    return DEFAULT_TIMEOUT_S


def apply_repo_bootstrap(
    source_repo: Path,
    worktree: Path,
    bootstrap_cfg: dict[str, Any] | None,
    *,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Apply configured `worktree_bootstrap` steps from `source_repo` into `worktree`."""
    result: dict[str, Any] = {
        "symlinks": [],
        "commands": [],
        "warnings": [],
    }
    if not isinstance(bootstrap_cfg, dict) or not bootstrap_cfg:
        return result

    src_root = Path(source_repo).resolve()
    wt_root = Path(worktree).resolve()
    if not src_root.is_dir() or not wt_root.is_dir():
        result["warnings"].append("worktree_bootstrap skipped: missing source or worktree directory")
        return result

    # 1. Shared symlinks (e.g., node_modules)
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
                if not wt_dest.resolve(strict=False).is_relative_to(wt_root):
                    result["warnings"].append(f"worktree_bootstrap: destination path escapes worktree: {rel}")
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
        _append_git_exclude(wt_root, excluded_patterns)

    # 2. Optional setup commands
    raw_commands = bootstrap_cfg.get("commands")
    if isinstance(raw_commands, list) and raw_commands:
        timeout = _resolve_timeout(bootstrap_cfg)
        cmd_env = dict(os.environ if env is None else env)
        extra_env = bootstrap_cfg.get("env")
        if isinstance(extra_env, dict):
            for k, v in extra_env.items():
                if isinstance(k, str) and k.strip() and isinstance(v, (str, int, float)):
                    cmd_env[k.strip()] = str(v)
        for cmd in raw_commands:
            if isinstance(cmd, list) and cmd and all(isinstance(part, str) for part in cmd):
                shell = False
                label = " ".join(cmd)
            elif isinstance(cmd, str) and cmd.strip():
                shell = True
                label = cmd.strip()
            else:
                result["warnings"].append(f"worktree_bootstrap: ignored invalid command entry {cmd!r}")
                continue
            try:
                proc = subprocess.run(
                    cmd if not shell else label,
                    cwd=str(wt_root),
                    env=cmd_env,
                    shell=shell,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                result["warnings"].append(f"worktree_bootstrap: command timed out after {timeout}s: {label}")
                result["commands"].append({"command": label, "ok": False, "error": "timeout"})
                continue
            except OSError as exc:
                result["warnings"].append(f"worktree_bootstrap: command failed to start ({exc}): {label}")
                result["commands"].append({"command": label, "ok": False, "error": str(exc)})
                continue
            ok = proc.returncode == 0
            entry: dict[str, Any] = {"command": label, "ok": ok, "returncode": proc.returncode}
            if not ok:
                tail = (proc.stderr or proc.stdout or "").strip()[-200:]
                if tail:
                    entry["error"] = tail
                result["warnings"].append(f"worktree_bootstrap: command exited {proc.returncode}: {label}")
            result["commands"].append(entry)

    return result
