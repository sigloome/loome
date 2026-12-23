"""GitLab intake hooks: parse issue refs and attach default completion callbacks.

Python standard library only.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

COMPLETION_EVENTS = [
    "work_item.done",
    "work_item.mr_ready",
    "work_item.test_deployed",
    "work_item.accepted",
    "work_item.merged",
    "work_item.released",
    "work_item.completed",
]
CALLBACK_ID = "cb-gitlab-completion"
DEFAULT_MODE = "auto"
_VALID_MODES = ("draft", "auto")

_REF_RE = re.compile(r"^([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#(\d+)$")
_ISSUE_URL_RE = re.compile(r"^/(.+?)(?:/-)?/issues/(\d+)(?:/|$)")


def _parse_url(url: str) -> dict[str, Any] | None:
    if not isinstance(url, str) or not url.strip():
        return None
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    m = _ISSUE_URL_RE.match(parsed.path)
    if not m:
        return None
    project = m.group(1).strip("/")
    iid = int(m.group(2))
    if not project or "/" not in project:
        return None
    return {
        "project": project,
        "iid": iid,
        "target": f"{project}#{iid}",
        "url": url.strip(),
    }


def parse_issue_ref(ref: str | None, links: list[str] | None = None) -> dict[str, Any] | None:
    """Parse `<project_path>#<iid>` (or a GitLab issue URL) into target metadata."""
    issue_url: str | None = None
    url_parsed: dict[str, Any] | None = None
    for link in links or []:
        if isinstance(link, str):
            cand = _parse_url(link)
            if cand is not None:
                url_parsed = cand
                issue_url = cand["url"]
                break

    if isinstance(ref, str) and ref.strip():
        cleaned = ref.strip()
        m = _REF_RE.fullmatch(cleaned)
        if m:
            project = m.group(1)
            iid = int(m.group(2))
            out: dict[str, Any] = {
                "project": project,
                "iid": iid,
                "target": f"{project}#{iid}",
            }
            if issue_url:
                out["url"] = issue_url
            return out
        cand = _parse_url(cleaned)
        if cand is not None:
            return cand

    return url_parsed


def _resolve_mode(config: dict[str, Any] | None) -> str:
    if not isinstance(config, dict):
        return DEFAULT_MODE
    adapters_cfg = config.get("adapters")
    if isinstance(adapters_cfg, dict):
        gl_cfg = adapters_cfg.get("gitlab")
        if isinstance(gl_cfg, dict) and gl_cfg.get("mode") in _VALID_MODES:
            return str(gl_cfg["mode"])
    for map_key in ("mode_by_adapter", "mode_by_source"):
        mapping = config.get(map_key)
        if isinstance(mapping, dict) and mapping.get("gitlab") in _VALID_MODES:
            return str(mapping["gitlab"])
    if config.get("mode") in _VALID_MODES:
        return str(config["mode"])
    return DEFAULT_MODE


def default_callbacks(
    item: dict[str, Any],
    *,
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build the default completion callback descriptor for a GitLab intake item (`mode: "auto"` by default)."""
    if not isinstance(item, dict) or item.get("source") != "gitlab":
        return []
    parsed = parse_issue_ref(item.get("ref"), item.get("links"))
    if parsed is None:
        return []
    target_meta: dict[str, Any] = {
        "project": parsed["project"],
        "iid": parsed["iid"],
    }
    if parsed.get("url"):
        target_meta["url"] = parsed["url"]
    return [{
        "id": CALLBACK_ID,
        "kind": "notify",
        "adapter": "gitlab",
        "target_kind": "issue",
        "target": parsed["target"],
        "target_meta": target_meta,
        "on": list(COMPLETION_EVENTS),
        "mention": True,
        "trust_zone": "internal_git",
        "mode": _resolve_mode(config),
        "gate": "issue_callback_reviewed",
    }]
