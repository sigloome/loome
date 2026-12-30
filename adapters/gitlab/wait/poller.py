"""Read-only incremental GitLab poller for ExternalWait (Issue/MR notes & MR approvals).

Uses injectable `api_get(endpoint)` (defaulting to `glab api` CLI, zero LLM tokens).
Pure structural extraction: zero hardcoded natural-language keyword/phrase lists.
Python standard library only.
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any, Callable
from urllib.parse import quote

DEFAULT_TIMEOUT_S = 30
_ISSUE_REF_RE = re.compile(r"^([^#!\s]+)#(\d+)$")
_MR_REF_RE = re.compile(r"^([^#!\s]+)!(\d+)$")
_TOKEN_RE = re.compile(r"\b(ew-[a-f0-9]{6,24}|EW-[A-Z0-9]{6,24})\b")


def parse_target_ref(target_ref: str) -> tuple[str, str, int] | None:
    """Parse `<group/repo>#<iid>` (issue) or `<group/repo>!<iid>` (mr)."""
    raw = str(target_ref or "").strip()
    m = _ISSUE_REF_RE.match(raw)
    if m:
        return ("issue", m.group(1), int(m.group(2)))
    m = _MR_REF_RE.match(raw)
    if m:
        return ("mr", m.group(1), int(m.group(2)))
    return None


def _default_api_get(endpoint: str, *, hostname: str | None = None, timeout: int = DEFAULT_TIMEOUT_S) -> Any:
    cmd = ["glab", "api"]
    if hostname:
        cmd.extend(["--hostname", hostname])
    cmd.append(endpoint)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"glab api failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[:240]}")
    text = (proc.stdout or "").strip()
    return json.loads(text) if text else []


def _extract_token(text: str) -> str | None:
    m = _TOKEN_RE.search(text or "")
    return m.group(1) if m else None


def _author_name(note: dict[str, Any]) -> str | None:
    author = note.get("author")
    if isinstance(author, dict):
        u = author.get("username") or author.get("name")
        if isinstance(u, str) and u.strip():
            return u.strip()
    if isinstance(author, str) and author.strip():
        return author.strip()
    return None


def _parse_cursor(cursor: Any) -> int:
    if cursor is None:
        return 0
    raw = str(cursor).strip()
    if raw.startswith("note:"):
        raw = raw[5:]
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def poll(
    wait: dict[str, Any],
    *,
    api_get: Callable[[str], Any] | None = None,
    hostname: str | None = None,
) -> dict[str, Any]:
    """Poll new Issue/MR comments (and MR approvals) after `wait['cursor']`."""
    target_ref = str(wait.get("target_ref") or "").strip()
    parsed = parse_target_ref(target_ref)
    if parsed is None:
        return {"events": [], "cursor": wait.get("cursor")}

    kind, project_path, iid = parsed
    encoded = quote(project_path, safe="")
    getter = api_get or (lambda ep: _default_api_get(ep, hostname=hostname))
    last_note_id = _parse_cursor(wait.get("cursor"))
    max_note_id = last_note_id
    events: list[dict[str, Any]] = []

    base_notes_ep = (
        f"projects/{encoded}/issues/{iid}/notes?sort=desc&order_by=created_at&per_page=100"
        if kind == "issue"
        else f"projects/{encoded}/merge_requests/{iid}/notes?sort=desc&order_by=created_at&per_page=100"
    )
    max_pages = 50
    for page in range(1, max_pages + 1):
        notes_ep = base_notes_ep if page == 1 else f"{base_notes_ep}&page={page}"
        notes = getter(notes_ep)
        if not isinstance(notes, list) or not notes:
            break
        saw_older_or_equal = False
        for note in notes:
            if not isinstance(note, dict):
                continue
            try:
                nid = int(note.get("id") or 0)
            except (TypeError, ValueError):
                nid = 0
            if last_note_id and nid and nid <= last_note_id:
                saw_older_or_equal = True
                continue
            if nid > max_note_id:
                max_note_id = nid
            if note.get("system") is True:
                continue
            body = str(note.get("body") or "")
            events.append({
                "channel": "gitlab",
                "source_ref": target_ref,
                "actor": _author_name(note),
                "event_type": "comment",
                "payload": body,
                "correlation_token": _extract_token(body),
                "idempotency_key": f"gitlab:{kind}:{project_path}:{iid}:note:{nid}",
                "received_at": note.get("created_at") or note.get("updated_at"),
            })
        if saw_older_or_equal or len(notes) < 100:
            break
    # Return new comment events in ascending note id order for predictable ingestion.
    events.sort(key=lambda e: _parse_cursor(str(e.get("idempotency_key") or "").rsplit(":", 1)[-1]))

    if kind == "mr":
        spec = wait.get("match_spec") if isinstance(wait.get("match_spec"), dict) else {}
        if spec.get("poll_approvals", True):
            try:
                approvals = getter(f"projects/{encoded}/merge_requests/{iid}/approvals")
            except RuntimeError as exc:
                msg = str(exc)
                if "403" in msg or "404" in msg:
                    approvals = None
                else:
                    raise
            if isinstance(approvals, dict):
                approved_by = approvals.get("approved_by")
                if isinstance(approved_by, list):
                    for entry in approved_by:
                        user = entry.get("user") if isinstance(entry, dict) else None
                        if not isinstance(user, dict):
                            continue
                        uname = str(user.get("username") or user.get("id") or "").strip()
                        if not uname:
                            continue
                        events.append({
                            "channel": "gitlab",
                            "source_ref": target_ref,
                            "actor": uname,
                            "event_type": "approval",
                            "payload": json.dumps({"approved": True, "user": uname, "mr": target_ref}, ensure_ascii=False),
                            "correlation_token": None,
                            "idempotency_key": f"gitlab:mr:{project_path}:{iid}:approval:{uname}",
                        })

    new_cursor = f"note:{max_note_id}" if max_note_id > last_note_id else wait.get("cursor")
    return {"events": events, "cursor": new_cursor}


PROVIDER = {"channel": "gitlab", "poll": poll}
