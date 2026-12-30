"""On-demand incremental DingTalk group-chat poller (non-@bot messages via `dws chat +chat-messages`).

Pure structural extraction: zero hardcoded natural-language keyword/phrase lists.
Python standard library only.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from typing import Any, Callable

DEFAULT_TIMEOUT_S = 30
DEFAULT_LIMIT = 50
_TOKEN_RE = re.compile(r"\b(ew-[a-f0-9]{6,24}|EW-[A-Z0-9]{6,24})\b")


def _extract_token(text: str) -> str | None:
    m = _TOKEN_RE.search(text or "")
    return m.group(1) if m else None


def _default_run_dws(args: list[str], *, dws_bin: str = "dws", timeout: int = DEFAULT_TIMEOUT_S) -> Any:
    cmd = [dws_bin, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"dws failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[:240]}")
    text = (proc.stdout or "").strip()
    return json.loads(text) if text else []


def _extract_messages(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [m for m in raw if isinstance(m, dict)]
    if isinstance(raw, dict):
        for key in ("messages", "items", "list", "data", "result"):
            val = raw.get(key)
            if isinstance(val, list):
                return [m for m in val if isinstance(m, dict)]
            if isinstance(val, dict):
                nested = _extract_messages(val)
                if nested:
                    return nested
    return []


def _message_id(msg: dict[str, Any]) -> str:
    for key in ("message_id", "msgId", "openMsgId", "id"):
        val = msg.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _message_ts(msg: dict[str, Any]) -> str:
    for key in ("created_at", "createTime", "sendTime", "timestamp"):
        val = msg.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _message_actor(msg: dict[str, Any]) -> str | None:
    for key in ("sender_id", "senderId", "senderNick", "sender", "actor"):
        val = msg.get(key)
        if isinstance(val, dict):
            u = val.get("staffId") or val.get("userId") or val.get("nick") or val.get("name")
            if u:
                return str(u).strip()
        elif val is not None and str(val).strip():
            return str(val).strip()
    return None


def _message_text(msg: dict[str, Any]) -> str:
    for key in ("text", "content", "body", "message"):
        val = msg.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            inner = val.get("content") or val.get("text")
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
    return ""


def poll(
    wait: dict[str, Any],
    *,
    runner: Callable[[list[str]], Any] | None = None,
    dws_bin: str = "dws",
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Incrementally fetch group messages for `wait['target_ref']` (conversation_id)."""
    conv_id = str(wait.get("target_ref") or "").strip()
    if not conv_id:
        return {"events": [], "cursor": wait.get("cursor")}

    run = runner or (lambda args: _default_run_dws(args, dws_bin=dws_bin))
    cursor = str(wait.get("cursor") or "").strip()
    args = ["chat", "+chat-messages", "--open-conversation-id", conv_id, "--limit", str(int(limit)), "--format", "json"]
    if cursor:
        args.extend(["--cursor", cursor])

    raw = run(args)
    msgs = _extract_messages(raw)
    events: list[dict[str, Any]] = []
    seen_cursor = cursor

    for msg in msgs:
        mid = _message_id(msg)
        ts = _message_ts(msg)
        marker = ts or mid
        if cursor and marker and marker <= cursor:
            continue
        if marker and (not seen_cursor or marker > seen_cursor):
            seen_cursor = marker
        text = _message_text(msg)
        if not text:
            continue
        actor = _message_actor(msg)
        if mid:
            idem_id = mid
        else:
            idem_id = hashlib.sha256(
                json.dumps(
                    {"c": conv_id, "e": "message", "a": actor or "", "p": text[:2000]},
                    sort_keys=True,
                    ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()[:24]
        events.append({
            "channel": "dingtalk",
            "source_ref": conv_id,
            "actor": actor,
            "event_type": "message",
            "payload": text,
            "correlation_token": _extract_token(text),
            "idempotency_key": f"dingtalk:{conv_id or 'dm'}:message:{idem_id}",
            "received_at": ts or None,
        })

    return {"events": events, "cursor": seen_cursor or wait.get("cursor")}


PROVIDER = {"channel": "dingtalk", "poll": poll}
