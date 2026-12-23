"""TAPD intake hooks: parse story/bug/task refs and attach default completion callbacks.

Python standard library only.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urlparse

COMPLETION_EVENTS = [
    "work_item.done",
    "work_item.mr_ready",
    "work_item.test_deployed",
    "work_item.accepted",
    "work_item.merged",
    "work_item.released",
    "work_item.completed",
]
CALLBACK_ID = "cb-tapd-completion"
DEFAULT_MODE = "auto"
_VALID_MODES = ("draft", "auto")

_ENTITY_TYPE_MAP = {
    "story": "story",
    "stories": "story",
    "bug": "bug",
    "bugs": "bug",
    "task": "task",
    "tasks": "task",
}

_SHORT_REF_RE = re.compile(r"^(story|stories|bug|bugs|task|tasks):([A-Za-z0-9_-]+)$", re.I)
_SCOPED_REF_RE = re.compile(r"^(?:tapd:)?(\d+):(story|stories|bug|bugs|task|tasks):([A-Za-z0-9_-]+)$", re.I)
_URL_STORY_RE = re.compile(r"^/(\d+)/prong/stories/view/(\d+)")
_URL_TASK_RE = re.compile(r"^/(\d+)/prong/tasks/view/(\d+)")
_URL_BUG_PATH_RE = re.compile(r"^/(\d+)/bugtrace/bugs/view(?:/(\d+))?")


def _parse_url(url: str) -> dict[str, Any] | None:
    if not isinstance(url, str) or not url.strip():
        return None
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    m = _URL_STORY_RE.match(parsed.path)
    if m:
        ws, eid = m.group(1), m.group(2)
        return {"workspace_id": ws, "entity_type": "story", "entity_id": eid, "target": f"{ws}:story:{eid}", "url": url.strip()}
    m = _URL_TASK_RE.match(parsed.path)
    if m:
        ws, eid = m.group(1), m.group(2)
        return {"workspace_id": ws, "entity_type": "task", "entity_id": eid, "target": f"{ws}:task:{eid}", "url": url.strip()}
    m = _URL_BUG_PATH_RE.match(parsed.path)
    if m:
        ws = m.group(1)
        eid = m.group(2) or (parse_qs(parsed.query).get("bug_id") or [None])[0]
        if eid:
            return {"workspace_id": ws, "entity_type": "bug", "entity_id": str(eid), "target": f"{ws}:bug:{eid}", "url": url.strip()}
    return None


def parse_tapd_ref(
    ref: str | None,
    links: list[str] | None = None,
    external_refs: list[str] | None = None,
) -> dict[str, Any] | None:
    """Parse TAPD refs (`story:<ID>`, `bug:<ID>`, `task:<ID>`, `tapd:<ws>:<type>:<ID>`, or TAPD URLs)."""
    url_info: dict[str, Any] | None = None
    for link in links or []:
        if isinstance(link, str):
            cand = _parse_url(link)
            if cand is not None:
                url_info = cand
                break

    ext_info: dict[str, Any] | None = None
    for eref in external_refs or []:
        if not isinstance(eref, str):
            continue
        m = _SCOPED_REF_RE.fullmatch(eref.strip())
        if m:
            ws = m.group(1)
            etype = _ENTITY_TYPE_MAP[m.group(2).lower()]
            eid = m.group(3)
            ext_info = {"workspace_id": ws, "entity_type": etype, "entity_id": eid, "target": f"{ws}:{etype}:{eid}"}
            break

    if isinstance(ref, str) and ref.strip():
        cleaned = ref.strip()
        m_scoped = _SCOPED_REF_RE.fullmatch(cleaned)
        if m_scoped:
            ws = m_scoped.group(1)
            etype = _ENTITY_TYPE_MAP[m_scoped.group(2).lower()]
            eid = m_scoped.group(3)
            out: dict[str, Any] = {
                "workspace_id": ws,
                "entity_type": etype,
                "entity_id": eid,
                "target": f"{ws}:{etype}:{eid}",
            }
            if url_info and url_info.get("url"):
                out["url"] = url_info["url"]
            return out

        m_short = _SHORT_REF_RE.fullmatch(cleaned)
        if m_short:
            etype = _ENTITY_TYPE_MAP[m_short.group(1).lower()]
            eid = m_short.group(2)
            ws = None
            if url_info and url_info.get("entity_id") == eid and url_info.get("workspace_id"):
                ws = url_info["workspace_id"]
            elif ext_info and ext_info.get("entity_id") == eid and ext_info.get("workspace_id"):
                ws = ext_info["workspace_id"]
            elif url_info and url_info.get("workspace_id"):
                ws = url_info["workspace_id"]
            elif ext_info and ext_info.get("workspace_id"):
                ws = ext_info["workspace_id"]
            out = {
                "entity_type": etype,
                "entity_id": eid,
                "target": f"{ws}:{etype}:{eid}" if ws else f"{etype}:{eid}",
            }
            if ws:
                out["workspace_id"] = ws
            if url_info and url_info.get("url"):
                out["url"] = url_info["url"]
            return out

        cand = _parse_url(cleaned)
        if cand is not None:
            return cand

    return ext_info or url_info


def _resolve_mode(config: dict[str, Any] | None) -> str:
    if not isinstance(config, dict):
        return DEFAULT_MODE
    adapters_cfg = config.get("adapters")
    if isinstance(adapters_cfg, dict):
        tp_cfg = adapters_cfg.get("tapd")
        if isinstance(tp_cfg, dict) and tp_cfg.get("mode") in _VALID_MODES:
            return str(tp_cfg["mode"])
    for map_key in ("mode_by_adapter", "mode_by_source"):
        mapping = config.get(map_key)
        if isinstance(mapping, dict) and mapping.get("tapd") in _VALID_MODES:
            return str(mapping["tapd"])
    if config.get("mode") in _VALID_MODES:
        return str(config["mode"])
    return DEFAULT_MODE


def default_callbacks(
    item: dict[str, Any],
    *,
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build the default completion callback descriptor for a TAPD intake item (`mode: "auto"` by default)."""
    if not isinstance(item, dict) or item.get("source") != "tapd":
        return []
    parsed = parse_tapd_ref(item.get("ref"), item.get("links"))
    if parsed is None:
        return []
    target_meta: dict[str, Any] = {
        "entity_type": parsed["entity_type"],
        "entity_id": parsed["entity_id"],
    }
    if parsed.get("workspace_id"):
        target_meta["workspace_id"] = parsed["workspace_id"]
    if parsed.get("url"):
        target_meta["url"] = parsed["url"]
    return [{
        "id": CALLBACK_ID,
        "kind": "notify",
        "adapter": "tapd",
        "target_kind": "issue",
        "target": parsed["target"],
        "target_meta": target_meta,
        "on": list(COMPLETION_EVENTS),
        "mention": True,
        "trust_zone": "internal_git",
        "mode": _resolve_mode(config),
        "gate": "issue_callback_reviewed",
    }]
