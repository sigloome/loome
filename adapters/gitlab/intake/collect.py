"""Read-only GitLab intake collector using `glab api` (Python stdlib only, zero LLM tokens)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

DEFAULT_PER_PAGE = 100
DEFAULT_MAX_PAGES = 10
DEFAULT_TIMEOUT_S = 30
MAX_SUMMARY_CHARS = 500

_PRIORITY_LABELS: tuple[tuple[str, frozenset[str]], ...] = (
    ("P0", frozenset({"优先级：紧急", "p0", "urgent"})),
    ("P1", frozenset({"优先级：高", "p1", "high"})),
    ("P2", frozenset({"优先级：中", "p2", "medium"})),
    ("P3", frozenset({"优先级：低", "p3", "low"})),
)


def _load_hooks():
    hooks_path = Path(__file__).resolve().with_name("hooks.py")
    spec = importlib.util.spec_from_file_location("loome_gitlab_intake_hooks", hooks_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {hooks_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOOKS = _load_hooks()
parse_issue_ref = _HOOKS.parse_issue_ref


def _extract_labels(raw: Any) -> list[str]:
    out: list[str] = []
    for entry in raw if isinstance(raw, list) else []:
        if isinstance(entry, str) and entry.strip():
            out.append(entry.strip())
        elif isinstance(entry, dict):
            name = entry.get("name")
            if isinstance(name, str) and name.strip():
                out.append(name.strip())
    return out


def _map_kind(labels: list[str]) -> str:
    lower = {lb.lower() for lb in labels}
    if "bug" in lower:
        return "bug"
    if "improvement" in lower or "enhancement" in lower:
        return "improvement"
    return "feature"


def _map_priority(labels: list[str]) -> str | None:
    lower = {lb.lower() for lb in labels}
    for priority, aliases in _PRIORITY_LABELS:
        if lower & aliases:
            return priority
    return None


def _trim_summary(raw: Any, limit: int = MAX_SUMMARY_CHARS) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _confirmed_assignee(issue: dict[str, Any], owner: str) -> str | None:
    owner_clean = owner.strip()
    owner_lower = owner_clean.lower()
    assignees = issue.get("assignees")
    if isinstance(assignees, list):
        for entry in assignees:
            if isinstance(entry, dict):
                uname = entry.get("username")
                if isinstance(uname, str) and uname.strip().lower() == owner_lower:
                    return owner_clean
        return None
    assignee = issue.get("assignee")
    if isinstance(assignee, dict):
        uname = assignee.get("username")
        if isinstance(uname, str) and uname.strip().lower() == owner_lower:
            return owner_clean
    return None


def _map_issue(issue: dict[str, Any], owner: str) -> dict[str, Any] | None:
    if not isinstance(issue, dict):
        return None
    assignee = _confirmed_assignee(issue, owner)
    if assignee is None:
        return None
    raw_title = issue.get("title")
    if not isinstance(raw_title, str) or not raw_title.strip():
        return None
    title = raw_title.strip()

    raw_url = issue.get("web_url")
    web_url = raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else None
    refs = issue.get("references")
    full_ref = refs.get("full") if isinstance(refs, dict) else None
    parsed = parse_issue_ref(full_ref, [web_url] if web_url else None)
    if parsed is None:
        return None

    labels = _extract_labels(issue.get("labels"))
    mapped: dict[str, Any] = {
        "source": "gitlab",
        "ref": parsed["target"],
        "title": title,
        "assignee": assignee,
        "kind": _map_kind(labels),
    }
    summary = _trim_summary(issue.get("description"))
    if summary:
        mapped["summary"] = summary
    author = issue.get("author")
    if isinstance(author, dict):
        req = author.get("username")
        if isinstance(req, str) and req.strip():
            mapped["requester"] = req.strip()
    priority = _map_priority(labels)
    if priority is not None:
        mapped["priority"] = priority
    created_at = issue.get("created_at")
    if isinstance(created_at, str) and created_at.strip():
        mapped["received_at"] = created_at.strip()
    due_date = issue.get("due_date")
    if isinstance(due_date, str) and due_date.strip():
        mapped["due"] = due_date.strip()
    if web_url:
        mapped["links"] = [web_url]
    return mapped


def _classify_glab_failure(returncode: int, stderr: str, stdout: str) -> tuple[str, str]:
    detail = (stderr or stdout or "").strip()
    lower = detail.lower()
    if re.search(r"\b401\b", lower) or any(
        tok in lower
        for tok in (
            "unauth",
            "not logged",
            "auth login",
            "authentication",
            "invalid token",
            "token expired",
            "token is required",
            "no token found",
        )
    ):
        code = "glab_unauthenticated"
    else:
        code = "glab_error"
    msg = f"glab api failed (exit {returncode}): {detail[:200]}" if detail else f"glab api failed (exit {returncode})"
    return code, msg


def collect(
    owner: str,
    *,
    per_page: int = DEFAULT_PER_PAGE,
    max_pages: int = DEFAULT_MAX_PAGES,
    timeout: int = DEFAULT_TIMEOUT_S,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> dict[str, Any]:
    """Collect open GitLab issues assigned to `owner` via `glab api` (strictly read-only)."""
    if not isinstance(owner, str) or not owner.strip():
        return {"items": [], "skipped": "no_owner", "warning": "no intake owner configured"}
    owner_clean = owner.strip()
    run_fn = runner or subprocess.run
    env = dict(os.environ)
    env["GLAB_CHECK_UPDATE"] = "false"
    env["GLAB_SEND_TELEMETRY"] = "false"
    env["GLAB_DEBUG_HTTP"] = "false"

    items: list[dict[str, Any]] = []
    seen_refs: set[str] = set()
    pages_fetched = 0

    for page in range(1, max_pages + 1):
        endpoint = (
            f"issues?assignee_username={quote(owner_clean, safe='')}"
            f"&scope=all&state=opened&per_page={per_page}&page={page}"
        )
        try:
            proc = run_fn(
                ["glab", "api", endpoint],
                capture_output=True,
                text=True,
                check=False,
                env=env,
                timeout=timeout,
            )
        except FileNotFoundError:
            msg = "glab CLI not found in PATH"
            return {"items": items, **({"skipped": "glab_unavailable"} if page == 1 else {}), "warning": msg}
        except subprocess.TimeoutExpired:
            msg = f"glab api timed out after {timeout}s"
            return {"items": items, **({"skipped": "glab_timeout"} if page == 1 else {}), "warning": msg}
        except OSError as exc:
            msg = f"failed to run glab: {exc}"
            return {"items": items, **({"skipped": "glab_unavailable"} if page == 1 else {}), "warning": msg}

        if proc.returncode != 0:
            code, msg = _classify_glab_failure(proc.returncode, proc.stderr or "", proc.stdout or "")
            return {"items": items, **({"skipped": code} if page == 1 else {}), "warning": msg}

        try:
            payload = json.loads(proc.stdout or "")
        except ValueError as exc:
            msg = f"glab api returned invalid JSON: {exc}"
            return {"items": items, **({"skipped": "glab_invalid_response"} if page == 1 else {}), "warning": msg}

        if not isinstance(payload, list):
            msg = f"glab api returned unexpected {type(payload).__name__} payload"
            return {"items": items, **({"skipped": "glab_invalid_response"} if page == 1 else {}), "warning": msg}

        pages_fetched = page
        if not payload:
            break

        for raw_issue in payload:
            mapped = _map_issue(raw_issue, owner_clean)
            if mapped is None or mapped["ref"] in seen_refs:
                continue
            seen_refs.add(mapped["ref"])
            items.append(mapped)

        if len(payload) < per_page:
            break

    return {"items": items, "pages": pages_fetched}
