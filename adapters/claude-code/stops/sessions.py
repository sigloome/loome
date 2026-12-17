"""Stop control's session-family port for Claude Code Desktop (see adapters/README.md, `stops/`).

The Desktop app keeps one metadata file per session (`claude-code-sessions/<..>/<..>/<listed id>.json`).
This port reads three linkage fields from it and nothing else: the session's own hook session id
(`cliSessionId`), the session it was started from (`spawnedFrom.sessionId`), and its working
directory and branch. Titles, prompts and reports in those files are never read out.

Standard library only, no process, no network. A missing or unreadable file means "unknown".
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

DIR_ENV = "CLAUDE_DESKTOP_SESSIONS_DIR"
MAX_DEPTH = 8


def sessions_dir(env) -> Path | None:
    override = env.get(DIR_ENV)
    if override:
        return Path(override).expanduser()
    home = Path(env.get("HOME") or Path.home())
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support" / "Claude"
    elif os.name == "nt":
        base = Path(env.get("APPDATA") or home / "AppData" / "Roaming") / "Claude"
    else:
        base = Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "Claude"
    return base / "claude-code-sessions"


def session_roots(env) -> list[Path]:
    """Where `sessions` looks: a caller that must miss nothing checks that all of it can be read."""
    root = sessions_dir(env)
    return [root] if root else []


def _entry(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("sessionId"), str):
        return None
    parent = data.get("spawnedFrom")
    return {"listed": data["sessionId"],
            "session": data.get("cliSessionId") if isinstance(data.get("cliSessionId"), str) else None,
            "parent": parent.get("sessionId") if isinstance(parent, dict) and isinstance(parent.get("sessionId"), str) else None,
            "cwd": data.get("cwd") if isinstance(data.get("cwd"), str) else None,
            "branch": data.get("branch") if isinstance(data.get("branch"), str) else None}


def _find(root: Path, listed: str) -> dict | None:
    if not listed or "/" in listed or listed.startswith("."):
        return None
    for path in root.glob(f"*/*/{listed}.json"):
        entry = _entry(path)
        if entry:
            return entry
    return None


def lineage(listed: str, env) -> list[dict]:
    """The sessions `listed` was started from, nearest first: [{listed, session}]."""
    root = sessions_dir(env)
    out: list[dict] = []
    if root is None or not root.is_dir():
        return out
    seen = {listed}
    entry = _find(root, listed)
    while entry and entry.get("parent") and entry["parent"] not in seen and len(out) < MAX_DEPTH:
        seen.add(entry["parent"])
        entry = _find(root, entry["parent"])
        if entry:
            out.append({"listed": entry["listed"], "session": entry["session"]})
    return out


def sessions(env, *, since_days: int = 3) -> list[dict]:
    """The sessions active in the last `since_days` days: [{listed, session, parent, cwd, branch}]."""
    root = sessions_dir(env)
    if root is None or not root.is_dir():
        return []
    cutoff = time.time() - since_days * 86400
    out = []
    for path in sorted(root.glob("*/*/local_*.json")):
        try:
            if path.is_symlink() or path.stat().st_mtime < cutoff:
                continue
        except OSError:
            continue
        entry = _entry(path)
        if entry:
            out.append(entry)
    return out
