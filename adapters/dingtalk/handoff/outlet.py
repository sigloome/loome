"""DingTalk HITL outlet for `core/handoff/hitl.py` (configured as `dingtalk` in `outlets`).

`send(item, config)` delivers a HITL item to the owner; `reply(origin, text, config)` posts a
normal message into a chat thread. Both send as the bot (`config["settings"]["robot_code"]`, from
`outlet_settings.dingtalk` in the autopilot config) and refuse without it. Both go through the existing handoff sender
(`sender.send`, which sanitizes and shells out to `dws`), so HTTP and redaction are not
re-implemented here.

Gap: the existing outbound path (`dws chat +messages-send`) carries text only.
`build_card` produces the interactive-card payload (one button per choice, callback value
`{"hitl_id", "choice"}`, recommended choice marked) as a pure function, but until a card
send path exists the delivered message is the text rendering of that card (`delivered_as`
in the receipt says which).

Python standard library only.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[2]
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))

from adapters.dingtalk.handoff import sender  # noqa: E402

ADAPTER = "dingtalk"
_ID_RE = re.compile(r"^H-[A-Za-z0-9]{4,32}$")
_NESTED_KEYS = ("value", "actionValue", "params", "cardPrivateData", "callbackData")


def build_card(item: dict[str, Any]) -> dict[str, Any]:
    """Interactive card for an item: title, body and one button per choice (pure)."""
    recommended = item.get("recommended")
    buttons = [
        {
            "text": f"{c} (recommended)" if c == recommended else c,
            "value": {"hitl_id": item["id"], "choice": c},
            "recommended": c == recommended,
        }
        for c in (item.get("choices") or [])
    ]
    return {
        "title": item.get("title") or "",
        "body": item.get("body") or "",
        "buttons": buttons,
        "free_text": not buttons,
        "deadline": item.get("deadline"),
    }


# A DingTalk Markdown link that, when tapped, sends its text from the reader to the chat (here: the bot).
SEND_LINK = "dtmd://dingtalkclient/sendMessage?content="


# Room left for the rendered message below the sender's 4000-character cut, so the links always fit.
RENDER_MAX = 3800
_INERT_BRACKETS = str.maketrans({"[": "［", "]": "］", "(": "（", ")": "）"})


def _md_text(text: str) -> str:
    """Item text made inert in Markdown: no link syntax and no tap-to-send scheme from item content."""
    # Full-width brackets instead of backslash escapes, which DingTalk Markdown may show literally.
    text = text.translate(_INERT_BRACKETS)
    return re.sub(r"(?i)dtmd:", "dtmd: ", text)


def _md_label(text: str) -> str:
    return _md_text(" ".join(text.split()))


def render_text(item: dict[str, Any]) -> str:
    """Text rendering of the card, for transports that cannot show buttons.

    With `quick_replies` the item is rendered for the bot's Markdown: a bold title and one
    tap-to-send link per quick reply, so the owner answers the bot with one tap.
    """
    quick = item.get("quick_replies") or []
    if quick:
        links = "  ".join(f"[{_md_label(q['label'])}]({SEND_LINK}{urllib.parse.quote(q['text'], safe='')})"
                          for q in quick)
        head = f"**{_md_label(item.get('title') or '')}**"
        tail = ([f"deadline: {item['deadline']}"] if item.get("deadline") else []) + ["—", links]
        room = RENDER_MAX - len(head) - sum(len(t) + 1 for t in tail) - 1
        body = _md_text(item.get("body") or "")
        if len(body) > room:
            body = body[:max(room - 1, 0)] + "…"
        return "\n".join([head, *([body] if body else []), *tail])
    card = build_card(item)
    lines = [card["title"]]
    if card["body"]:
        lines.append(card["body"])
    if card["deadline"]:
        lines.append(f"deadline: {card['deadline']}")
    for n, btn in enumerate(card["buttons"], 1):
        lines.append(f"{n}. {btn['text']}")
    if card["buttons"]:
        lines.append(f"answer: hitl answer {item['id']} <choice> --by <you>")
    else:
        lines.append(f"answer: hitl answer {item['id']} <text> --by <you>")
    return "\n".join(lines)


def parse_card_action(payload: Any) -> tuple[str, str]:
    """`(hitl_id, choice)` from a card button callback; raises ValueError when malformed.

    The caller (the bot's card handler) must check that the clicker is the owner.
    """
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except ValueError as exc:
            raise ValueError(f"card action is not JSON: {exc}") from exc
    for _ in range(3):
        if not isinstance(payload, dict):
            break
        if "hitl_id" in payload:
            break
        inner = next((payload[k] for k in _NESTED_KEYS if k in payload), None)
        if isinstance(inner, str):
            try:
                inner = json.loads(inner)
            except ValueError:
                inner = None
        if inner is None:
            break
        payload = inner
    if not isinstance(payload, dict):
        raise ValueError("card action has no HITL payload")
    hitl_id, choice = payload.get("hitl_id"), payload.get("choice")
    if not isinstance(hitl_id, str) or not _ID_RE.fullmatch(hitl_id):
        raise ValueError(f"card action has an invalid hitl_id: {hitl_id!r}")
    if not isinstance(choice, str) or not choice.strip():
        raise ValueError("card action has no choice")
    return hitl_id, choice.strip()


def _owner_id(ctx: dict[str, Any]) -> str | None:
    """The routing owner's DM address on this adapter (from the context core passes)."""
    dm = ctx.get("owner_dm") if isinstance(ctx, dict) else None
    if isinstance(dm, dict) and dm.get("adapter") == ADAPTER and dm.get("target"):
        return str(dm["target"])
    return None


def target(item: dict[str, Any], ctx: dict[str, Any]) -> dict[str, str] | None:
    """The owner DM this outlet sends to; core checks it against the G2 allowlist."""
    owner = _owner_id(ctx)
    return {"adapter": ADAPTER, "target_kind": "dm", "target": owner} if owner else None


def _bot_kwargs(ctx: dict[str, Any] | None) -> dict[str, Any]:
    """Sender arguments for a send as the bot (`outlet_settings.dingtalk.robot_code`).

    HITL messages always come from the bot, so the owner answers them to the bot; there is no
    fallback to the owner's own account. Raises when no robot code is configured.
    """
    settings = (ctx or {}).get("settings") if isinstance(ctx, dict) else None
    code = settings.get("robot_code") if isinstance(settings, dict) else None
    if not isinstance(code, str) or not code.strip():
        raise sender.HandoffError("dingtalk outlet sends as the bot: set outlet_settings.dingtalk.robot_code "
                                  "in the autopilot config", "usage")
    return {"send_mode": "bot", "robot_code": code.strip()}


def send(item: dict[str, Any], ctx: dict[str, Any], *, run_cmd: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Send the item to the owner as the bot; returns a receipt and never raises."""
    owner = _owner_id(ctx)
    if not owner:
        return {"ok": False, "error": "no owner DM address for this adapter"}
    draft = {"target_kind": "dm", "target": owner, "body": render_text(item), "title": item.get("title")}
    try:
        res = sender.send(draft, **_bot_kwargs(ctx), **({"run_cmd": run_cmd} if run_cmd else {}))
    except Exception as exc:  # noqa: BLE001 - failures are receipts, not crashes
        return {"ok": False, "error": str(exc)}
    # TODO: once a card send path exists, a "degraded" receipt must not count as delivered
    # for G4, so the item is re-sent as a card; until then the text message is final.
    return {"ok": True, "degraded": "text", "external_ref": res.get("external_ref")}


def _thread_target(origin: dict[str, Any]) -> tuple[str, str] | None:
    thread = origin.get("thread") if isinstance(origin.get("thread"), dict) else origin
    kind, tgt = thread.get("target_kind"), thread.get("target")
    if kind in ("group", "dm") and tgt:
        return kind, str(tgt)
    conv = thread.get("conversation_type")
    if conv == "group" and thread.get("conversation_id"):
        return "group", str(thread["conversation_id"])
    if conv == "direct" and (thread.get("actor_id") or thread.get("conversation_id")):
        return "dm", str(thread.get("actor_id") or thread["conversation_id"])
    return None


def reply_target(origin: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, str] | None:
    """The thread a reply goes to, for core's G2 and owner-only decision."""
    dest = _thread_target(origin)
    return {"adapter": ADAPTER, "target_kind": dest[0], "target": dest[1]} if dest else None


def reply(origin: dict[str, Any], text: str, ctx: dict[str, Any] | None = None, *,
          run_cmd: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Post a normal message to the originating thread (through the handoff sender)."""
    dest = _thread_target(origin)
    if dest is None:
        return {"ok": False, "error": "origin has no usable thread target"}
    draft = {"target_kind": dest[0], "target": dest[1], "body": text}
    try:
        res = sender.send(draft, **_bot_kwargs(ctx), **({"run_cmd": run_cmd} if run_cmd else {}))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "external_ref": res.get("external_ref")}
