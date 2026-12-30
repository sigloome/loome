"""Incremental TAPD poller for ExternalWait (comments and status changes).

Accepts an injectable `client` implementing `get_comments(entity_type, workspace_id, entity_id, since)`
and optional `get_entity(entity_type, workspace_id, entity_id)`. Gracefully returns no events when no
live TAPD client is configured.

Pure structural extraction: zero hardcoded natural-language keyword/phrase lists.
Python standard library only.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

_TAPD_REF_RE = re.compile(r"^(?:tapd:)?(story|bug|task):([A-Za-z0-9_-]+):([A-Za-z0-9_-]+)$", re.IGNORECASE)
_TOKEN_RE = re.compile(r"\b(ew-[a-f0-9]{6,24}|EW-[A-Z0-9]{6,24})\b")


def parse_target_ref(target_ref: str) -> tuple[str, str, str] | None:
    """Parse `[tapd:]<story|bug|task>:<workspace_id>:<entity_id>`."""
    m = _TAPD_REF_RE.match(str(target_ref or "").strip())
    if not m:
        return None
    return (m.group(1).lower(), m.group(2), m.group(3))


def _extract_token(text: str) -> str | None:
    m = _TOKEN_RE.search(text or "")
    return m.group(1) if m else None


def poll(wait: dict[str, Any], *, client: Any = None) -> dict[str, Any]:
    """Poll TAPD comments (and optional status changes) for `wait['target_ref']`."""
    if client is None:
        return {"events": [], "cursor": wait.get("cursor")}

    target_ref = str(wait.get("target_ref") or "").strip()
    parsed = parse_target_ref(target_ref)
    if parsed is None:
        return {"events": [], "cursor": wait.get("cursor")}

    entity_type, workspace_id, entity_id = parsed
    cursor = str(wait.get("cursor") or "").strip()
    new_cursor = cursor
    events: list[dict[str, Any]] = []

    get_comments = getattr(client, "get_comments", None)
    if callable(get_comments):
        comments = get_comments(entity_type, workspace_id, entity_id, since=cursor or None) or []
        for c in comments:
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id") or "").strip()
            created = str(c.get("created") or c.get("modified") or "").strip()
            marker = created or cid
            if cursor and marker and marker <= cursor:
                continue
            if marker and (not new_cursor or marker > new_cursor):
                new_cursor = marker
            body = str(c.get("description") or c.get("body") or c.get("content") or "")
            actor = str(c.get("author") or c.get("creator") or "").strip() or None
            if cid or marker:
                idem_part = cid or marker
            else:
                idem_part = hashlib.sha256(
                    json.dumps(
                        {"e": entity_type, "w": workspace_id, "i": entity_id, "a": actor or "", "b": body[:2000]},
                        sort_keys=True,
                        ensure_ascii=False,
                    ).encode("utf-8")
                ).hexdigest()[:24]
            events.append({
                "channel": "tapd",
                "source_ref": target_ref,
                "actor": actor,
                "event_type": "comment",
                "payload": body,
                "correlation_token": _extract_token(body),
                "idempotency_key": f"tapd:{entity_type}:{workspace_id}:{entity_id}:comment:{idem_part}",
                "received_at": created or None,
            })

    get_entity = getattr(client, "get_entity", None)
    if callable(get_entity):
        ent = get_entity(entity_type, workspace_id, entity_id)
        if isinstance(ent, dict) and ent.get("status"):
            status_val = str(ent["status"]).strip()
            modified = str(ent.get("modified") or "").strip()
            events.append({
                "channel": "tapd",
                "source_ref": target_ref,
                "actor": str(ent.get("current_owner") or "").strip() or None,
                "event_type": "status_change",
                "payload": json.dumps({"status": status_val, "entity_type": entity_type, "id": entity_id}, ensure_ascii=False),
                "correlation_token": None,
                "idempotency_key": f"tapd:{entity_type}:{workspace_id}:{entity_id}:status:{status_val}:{modified}",
                "received_at": modified or None,
            })

    return {"events": events, "cursor": new_cursor or wait.get("cursor")}


PROVIDER = {"channel": "tapd", "poll": poll}
