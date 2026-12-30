"""DingTalk Stream/card Push hook adapter for ExternalWait.

Normalizes inbound DingTalk Stream messages and card callback payloads into
ExternalWait `ingest_event` dicts, skipping internal bot control commands and
enforcing structural-only token extraction (no hardcoded natural-language wordlists).
Python standard library only.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))

_TOKEN_RE = re.compile(r"\b(ew-[a-f0-9]{6,24}|EW-[A-Z0-9]{6,24})\b")
_INTERNAL_CARD_EVENTS = frozenset({"handoff_send", "handoff_reject", "hitl_answer"})
_NESTED_CARD_KEYS = ("context", "value", "actionValue", "params", "cardPrivateData", "callbackData")


def extract_token(text: str | None) -> str | None:
    """Extract a verbatim structural wait token (`EW-XXXXXXXX` or `ew-...`) if present."""
    if not isinstance(text, str) or not text:
        return None
    m = _TOKEN_RE.search(text)
    return m.group(1) if m else None


def _unwrap_card_dict(payload: Any) -> dict[str, Any] | None:
    cur = payload
    if isinstance(cur, (str, bytes)):
        try:
            cur = json.loads(cur)
        except ValueError:
            return None
    for _ in range(3):
        if not isinstance(cur, dict):
            return None
        if "event" in cur:
            return cur
        nxt = next((cur[k] for k in _NESTED_CARD_KEYS if k in cur), None)
        if isinstance(nxt, str):
            try:
                nxt = json.loads(nxt)
            except ValueError:
                nxt = None
        if nxt is None:
            return cur
        cur = nxt
    return cur if isinstance(cur, dict) else None


def is_internal_card_event(card_action: Any) -> bool:
    """Return True for internal bot control card events that must not enter ExternalWait."""
    parsed = _unwrap_card_dict(card_action)
    if not isinstance(parsed, dict):
        return False
    return str(parsed.get("event") or "").strip().lower() in _INTERNAL_CARD_EVENTS


def _stable_idempotency_key(conv_id: str, event_type: str, actor: str | None, msg_id: str, payload: str) -> str:
    if msg_id:
        return f"dingtalk:{conv_id or 'dm'}:{event_type}:{msg_id}"
    digest = hashlib.sha256(
        json.dumps({"c": conv_id, "e": event_type, "a": actor or "", "p": payload}, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:24]
    return f"dingtalk:{conv_id or 'dm'}:{event_type}:{digest}"


def parse_stream_event(message: dict[str, Any], *, event_type: str = "message") -> dict[str, Any] | None:
    """Normalize a DingTalk Stream message or card callback envelope for `external_wait.ingest_event`."""
    if not isinstance(message, dict):
        return None
    conv_id = str(message.get("conversation_id") or message.get("openConversationId") or "").strip()
    actor = str(message.get("staff_id") or message.get("senderId") or message.get("sender_id") or "").strip() or None
    msg_id = str(
        message.get("messageId")
        or message.get("message_id")
        or message.get("msgId")
        or message.get("openMsgId")
        or ""
    ).strip()

    if event_type == "card_action" or message.get("card_action") is not None:
        raw_card = message.get("card_action")
        if raw_card is None:
            return None
        if is_internal_card_event(raw_card):
            return None
        payload = json.dumps(raw_card, ensure_ascii=False) if not isinstance(raw_card, str) else raw_card
        payload = payload.strip()[:2000]
        if not payload:
            return None
        etype = "card_action"
    else:
        raw_text = message.get("text")
        if isinstance(raw_text, dict):
            payload = str(raw_text.get("content") or raw_text.get("text") or "")
        else:
            payload = str(raw_text or "")
        payload = payload.strip()[:2000]
        if not payload:
            return None
        etype = str(event_type or "message")

    return {
        "channel": "dingtalk",
        "source_ref": conv_id,
        "actor": actor,
        "event_type": etype,
        "payload": payload,
        "correlation_token": extract_token(payload),
        "idempotency_key": _stable_idempotency_key(conv_id, etype, actor, msg_id, payload),
    }


def push_event(
    store: Any,
    message: dict[str, Any],
    *,
    event_type: str = "message",
    state_root: Path | str | None = None,
    llm_judge: Callable[[str, dict[str, Any]], Any] | None = None,
) -> dict[str, Any] | None:
    """Parse a DingTalk Stream/card push envelope and ingest it into `core/workflow/external_wait`."""
    ev = parse_stream_event(message, event_type=event_type)
    if ev is None:
        return None
    from core.workflow import external_wait as external_wait_mod  # noqa: E402
    judge = llm_judge if llm_judge is not None else external_wait_mod.default_llm_judge(state_root)
    return external_wait_mod.ingest_event(
        store,
        channel=ev["channel"],
        source_ref=ev["source_ref"],
        actor=ev["actor"],
        event_type=ev["event_type"],
        payload=ev["payload"],
        correlation_token=ev["correlation_token"],
        idempotency_key=ev["idempotency_key"],
        state_root=state_root,
        llm_judge=judge,
    )
