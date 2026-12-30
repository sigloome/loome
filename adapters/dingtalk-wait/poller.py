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
DEFAULT_MAX_PAGES = 10
_TOKEN_RE = re.compile(r"\b(ew-[a-f0-9]{6,24}|EW-[A-Z0-9]{6,24})\b")
_TS_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _extract_token(text: str) -> str | None:
    m = _TOKEN_RE.search(text or "")
    return m.group(1) if m else None


def _valid_conv_id(value: Any) -> str:
    raw = str(value or "").strip()
    if (
        not raw
        or len(raw) > 1024
        or raw.startswith("-")
        or not raw.isprintable()
        or any(c.isspace() for c in raw)
    ):
        return ""
    return raw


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


def _next_page_cursor(raw: Any) -> str:
    """Extract an opaque `nextCursor` pagination token for fetching older pages."""
    if not isinstance(raw, dict):
        return ""
    if raw.get("hasMore") is False:
        return ""
    for key in ("nextCursor", "next_cursor"):
        val = raw.get(key)
        if isinstance(val, str):
            tok = val.strip()
            if tok and not tok.startswith("-") and not any(c.isspace() for c in tok):
                return tok
    for container_key in ("data", "result"):
        nested = raw.get(container_key)
        if isinstance(nested, dict):
            found = _next_page_cursor(nested)
            if found:
                return found
    return ""


def _message_id(msg: dict[str, Any]) -> str:
    for key in ("messageId", "message_id", "msgId", "openMsgId", "id"):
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


def _parse_watermark(raw: Any) -> tuple[str, str]:
    """Parse stored watermark cursor into `(timestamp, message_id)`."""
    s = str(raw or "").strip()
    if not s:
        return "", ""
    if "|" in s:
        ts_part, mid_part = s.split("|", 1)
        return ts_part.strip(), mid_part.strip()
    if _TS_PREFIX_RE.match(s):
        return s, ""
    return "", s


def _format_watermark(ts: str, mid: str) -> str | None:
    if ts and mid:
        return f"{ts}|{mid}"
    return ts or mid or None


def poll(
    wait: dict[str, Any],
    *,
    runner: Callable[[list[str]], Any] | None = None,
    dws_bin: str = "dws",
    limit: int = DEFAULT_LIMIT,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> dict[str, Any]:
    """Incrementally fetch group messages for `wait['target_ref']` (conversation_id).

    `dws chat +chat-messages` returns newest-first pages where `--cursor` is an opaque
    pagination token for older history (NOT a `since` timestamp filter). We always start
    at the newest page without `--cursor`, follow `nextCursor` only until hitting the
    stored watermark (`ts|messageId` or `ts`), and emit new events in chronological order.
    """
    conv_id = _valid_conv_id(wait.get("target_ref"))
    if not conv_id:
        return {"events": [], "cursor": wait.get("cursor")}

    run = runner or (lambda args: _default_run_dws(args, dws_bin=dws_bin))
    prev_ts, prev_mid = _parse_watermark(wait.get("cursor"))
    has_watermark = bool(prev_ts or prev_mid)
    page_budget = max(1, int(max_pages)) if has_watermark else 1
    base_args = [
        "chat",
        "+chat-messages",
        "--conversation-id",
        conv_id,
        "--limit",
        str(max(1, int(limit))),
        "--format",
        "json",
    ]

    new_msgs_newest_first: list[dict[str, Any]] = []
    newest_wm: str | None = None
    page_cursor = ""
    seen_page_cursors: set[str] = set()

    for _ in range(page_budget):
        args = [*base_args, "--cursor", page_cursor] if page_cursor else list(base_args)
        raw = run(args)
        msgs = _extract_messages(raw)
        if not msgs:
            break

        # Real `dws chat +chat-messages` returns newest-first; normalize ascending mocks too.
        ts_list = [t for m in msgs if (t := _message_ts(m))]
        ordered = list(reversed(msgs)) if (len(ts_list) >= 2 and ts_list[0] < ts_list[-1]) else msgs

        hit_watermark = False
        for msg in ordered:
            mid = _message_id(msg)
            ts = _message_ts(msg)
            if prev_mid and mid and mid == prev_mid:
                hit_watermark = True
                break
            if prev_ts and ts:
                if prev_mid:
                    if ts < prev_ts:
                        hit_watermark = True
                        break
                elif ts <= prev_ts:
                    hit_watermark = True
                    break
            if newest_wm is None:
                newest_wm = _format_watermark(ts, mid)
            new_msgs_newest_first.append(msg)

        if hit_watermark:
            break
        nxt = _next_page_cursor(raw)
        if not nxt or nxt in seen_page_cursors:
            break
        seen_page_cursors.add(nxt)
        page_cursor = nxt

    events: list[dict[str, Any]] = []
    for msg in reversed(new_msgs_newest_first):
        text = _message_text(msg)
        if not text:
            continue
        mid = _message_id(msg)
        ts = _message_ts(msg)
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

    return {"events": events, "cursor": newest_wm or wait.get("cursor")}


PROVIDER = {"channel": "dingtalk", "poll": poll}
