"""Worktree <-> Issue/MR metadata sync adapter for Orca (standard library only).

Wraps verified Orca CLI commands (`orca worktree set`, `orca worktree list`, `orca reference add`)
so loome can bind issue/MR metadata onto Orca worktrees and discover manual Orca worktrees for
adoption without duplicating worktree UI or host logic inside `core/`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT = 30
SELECTOR_PREFIXES = ("identity:", "id:", "folder:", "name:", "branch:", "issue:", "path:")
SPECIAL_SELECTORS = ("active", "current")
GITHUB_ISSUE_RE = re.compile(r"^https?://(?:www\.)?github\.com/[^/]+/[^/]+/issues/(\d+)(?:[/?#].*)?$", re.I)
GITHUB_PR_RE = re.compile(r"^https?://(?:www\.)?github\.com/[^/]+/[^/]+/pull/(\d+)(?:[/?#].*)?$", re.I)
LINEAR_RE = re.compile(r"^https?://(?:www\.)?linear\.app/", re.I)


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


def selector_for(worktree: str | Path) -> str:
    """Normalize a worktree path or Orca selector (`path:`, `branch:`, `name:`, etc.)."""
    raw = str(worktree).strip()
    if not raw:
        raise ValueError("worktree must be a non-empty path or selector")
    if raw in SPECIAL_SELECTORS or raw.startswith(SELECTOR_PREFIXES):
        return raw
    return f"path:{raw}"


def _parse_json_stdout(stdout: str) -> Any:
    text = stdout.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _run_orca(cmd: list[str], *, timeout: int = DEFAULT_TIMEOUT) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return {"ok": False, "error": "orca_not_found", "command": cmd, "data": None}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timeout after {timeout}s", "command": cmd, "data": None}
    except OSError as exc:
        return {"ok": False, "error": str(exc), "command": cmd, "data": None}

    parsed = _parse_json_stdout(proc.stdout)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
        return {
            "ok": False,
            "error": detail,
            "returncode": proc.returncode,
            "command": cmd,
            "data": parsed,
        }
    return {
        "ok": True,
        "returncode": 0,
        "command": cmd,
        "data": parsed,
        "stdout": proc.stdout,
    }


def _route_issue_flag(issue_url: str) -> tuple[str, str]:
    """Map an issue URL/ref to the matching `orca worktree set` option."""
    val = issue_url.strip()
    if val.lower() == "null":
        return "--gitlab-issue", "null"
    m_gh = GITHUB_ISSUE_RE.match(val)
    if m_gh:
        return "--issue", m_gh.group(1)
    if LINEAR_RE.match(val):
        return "--linear-issue", val
    return "--gitlab-issue", val


def _route_mr_flag(mr_url: str) -> tuple[str, str]:
    """Map an MR/PR URL/ref to the matching `orca worktree set` option."""
    val = mr_url.strip()
    if val.lower() == "null":
        return "--gitlab-mr", "null"
    m_gh = GITHUB_PR_RE.match(val)
    if m_gh:
        return "--pr", m_gh.group(1)
    return "--gitlab-mr", val


def build_set_command(
    worktree: str | Path,
    *,
    issue_url: str | None = None,
    mr_url: str | None = None,
    title: str | None = None,
    display_name: str | None = None,
    comment: str | None = None,
    workspace_status: str | None = None,
    unread: bool | None = None,
    gitlab_issue: str | None = None,
    gitlab_mr: str | None = None,
    linear_issue: str | None = None,
    github_issue: str | int | None = None,
    github_pr: str | int | None = None,
    json_output: bool = True,
    orca_bin: str = "orca",
) -> list[str]:
    """Build an `orca worktree set` argv list from metadata fields.

    Returns an empty list when no metadata fields are supplied.
    """
    sel = selector_for(worktree)
    flags: list[str] = []

    effective_name = display_name if display_name is not None else title
    if effective_name is not None:
        flags.extend(["--display-name", str(effective_name)])

    if gitlab_issue is not None:
        flags.extend(["--gitlab-issue", str(gitlab_issue)])
    elif issue_url is not None and issue_url.strip():
        flag, val = _route_issue_flag(issue_url)
        flags.extend([flag, val])

    if gitlab_mr is not None:
        flags.extend(["--gitlab-mr", str(gitlab_mr)])
    elif mr_url is not None and mr_url.strip():
        flag, val = _route_mr_flag(mr_url)
        flags.extend([flag, val])

    if linear_issue is not None:
        flags.extend(["--linear-issue", str(linear_issue)])
    if github_issue is not None:
        flags.extend(["--issue", str(github_issue)])
    if github_pr is not None:
        flags.extend(["--pr", str(github_pr)])
    if comment is not None:
        flags.extend(["--comment", str(comment)])
    if workspace_status is not None:
        flags.extend(["--workspace-status", str(workspace_status)])
    if unread is True:
        flags.append("--unread")
    elif unread is False:
        flags.append("--read")

    if not flags:
        return []

    cmd = [orca_bin, "worktree", "set", "--worktree", sel, *flags]
    if json_output:
        cmd.append("--json")
    return cmd


def sync_worktree_metadata(
    worktree: str | Path,
    *,
    issue_url: str | None = None,
    mr_url: str | None = None,
    title: str | None = None,
    display_name: str | None = None,
    comment: str | None = None,
    workspace_status: str | None = None,
    unread: bool | None = None,
    gitlab_issue: str | None = None,
    gitlab_mr: str | None = None,
    linear_issue: str | None = None,
    github_issue: str | int | None = None,
    github_pr: str | int | None = None,
    orca_bin: str | Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Bind loome issue/MR/title/status metadata onto an Orca worktree."""
    sel = selector_for(worktree)
    resolved = resolve_orca_bin(orca_bin)
    if not resolved:
        return {"ok": False, "error": "orca_not_found", "worktree": sel, "command": [], "data": None}

    cmd = build_set_command(
        sel,
        issue_url=issue_url,
        mr_url=mr_url,
        title=title,
        display_name=display_name,
        comment=comment,
        workspace_status=workspace_status,
        unread=unread,
        gitlab_issue=gitlab_issue,
        gitlab_mr=gitlab_mr,
        linear_issue=linear_issue,
        github_issue=github_issue,
        github_pr=github_pr,
        json_output=True,
        orca_bin=resolved,
    )
    if not cmd:
        return {"ok": True, "changed": False, "worktree": sel, "command": [], "data": None}

    res = _run_orca(cmd, timeout=timeout)
    res["worktree"] = sel
    res["changed"] = bool(res["ok"])
    return res


def sync(binding: dict[str, Any]) -> dict[str, Any]:
    """Adapter hook entry point for `worktree_bind.sync_worktree_metadata`."""
    if not isinstance(binding, dict):
        return {"ok": True, "skipped": True, "reason": "invalid_binding", "changed": False}
    raw_wt = binding.get("worktree") or binding.get("path")
    worktree = raw_wt.strip() if isinstance(raw_wt, str) and raw_wt.strip() else None
    if not worktree:
        return {"ok": True, "skipped": True, "reason": "no_worktree", "changed": False}

    def _str(key: str) -> str | None:
        val = binding.get(key)
        return val.strip() if isinstance(val, str) and val.strip() else None

    issue_url = _str("issue_url") or _str("work_item_ref") or _str("issue_ref")
    mr_url = _str("mr_url")
    title = _str("title") or _str("display_name")
    if not (issue_url or mr_url or title):
        return {"ok": True, "skipped": True, "reason": "nothing_to_sync", "changed": False}

    orca_bin = resolve_orca_bin(binding.get("orca_bin"))
    if not orca_bin:
        return {"ok": True, "skipped": True, "reason": "orca_not_found", "changed": False}

    return sync_worktree_metadata(
        worktree,
        issue_url=issue_url,
        mr_url=mr_url,
        title=title,
        orca_bin=orca_bin,
    )


def attach_references(
    worktree: str | Path,
    urls: list[str] | tuple[str, ...],
    *,
    reference_site: str | None = None,
    orca_bin: str | Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Attach review/issue URLs to a workspace via `orca reference add`."""
    sel = selector_for(worktree)
    clean_urls = [u.strip() for u in urls if isinstance(u, str) and u.strip()]
    if not clean_urls:
        return {"ok": True, "changed": False, "worktree": sel, "command": [], "data": None}

    resolved = resolve_orca_bin(orca_bin)
    if not resolved:
        return {"ok": False, "error": "orca_not_found", "worktree": sel, "command": [], "data": None}

    cmd = [resolved, "reference", "add", "--worktree", sel]
    for url in clean_urls:
        cmd.extend(["--url", url])
    if reference_site:
        cmd.extend(["--reference-site", reference_site])
    cmd.append("--json")

    res = _run_orca(cmd, timeout=timeout)
    res["worktree"] = sel
    res["changed"] = bool(res["ok"])
    return res


def _extract_worktrees(parsed: Any) -> list[dict[str, Any]]:
    if isinstance(parsed, list):
        return [row for row in parsed if isinstance(row, dict)]
    if isinstance(parsed, dict):
        for key in ("worktrees", "items", "rows", "data"):
            val = parsed.get(key)
            if isinstance(val, list):
                return [row for row in val if isinstance(row, dict)]
    return []


def list_orca_worktrees(
    *,
    repo: str | None = None,
    limit: int | None = None,
    orca_bin: str | Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """List Orca-managed worktrees via `orca worktree list --json`."""
    resolved = resolve_orca_bin(orca_bin)
    if not resolved:
        return {"ok": False, "error": "orca_not_found", "worktrees": [], "command": [], "data": None}

    cmd = [resolved, "worktree", "list"]
    if repo:
        cmd.extend(["--repo", repo])
    if limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        cmd.extend(["--limit", str(limit)])
    cmd.append("--json")

    res = _run_orca(cmd, timeout=timeout)
    res["worktrees"] = _extract_worktrees(res.get("data")) if res["ok"] else []
    return res


def discover_adoptable_worktrees(
    known_paths: set[str] | list[str] | tuple[str, ...],
    *,
    repo: str | None = None,
    limit: int | None = None,
    orca_bin: str | Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Discover manual Orca worktrees not yet tracked in `known_paths` so loome can adopt them."""
    listed = list_orca_worktrees(repo=repo, limit=limit, orca_bin=orca_bin, timeout=timeout)
    if not listed["ok"]:
        return {**listed, "adoptable": []}

    normalized_known = {
        str(Path(p).expanduser().resolve())
        for p in known_paths
        if isinstance(p, (str, Path)) and str(p).strip()
    }
    adoptable: list[dict[str, Any]] = []
    for row in listed["worktrees"]:
        raw_path = row.get("path") or row.get("worktreePath") or row.get("directory")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        norm = str(Path(raw_path).expanduser().resolve())
        if norm not in normalized_known:
            adoptable.append(row)
    return {**listed, "adoptable": adoptable}
