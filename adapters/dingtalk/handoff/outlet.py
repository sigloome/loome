"""DingTalk HITL outlet for `core/handoff/hitl.py` (configured as `dingtalk` in `outlets`).

`send(item, config)` delivers a HITL item to the owner as a card; `reply(origin, text, config)` posts a
normal message into a chat thread. Both send as the bot (`config["settings"]["robot_code"]`, from
`outlet_settings.dingtalk` in the autopilot config) and refuse without it.

A card is built by `card.item_card` (a spec dict) and sent with `sender.send_card`, i.e.
`dws dev connect notify`, which renders the card and, when the card cannot be delivered, its text form;
the receipt then carries `degraded: "text"`. Replies go through the handoff sender (`sender.send`).
Neither re-implements HTTP or redaction.

Python standard library only.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[2]
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))

from adapters.dingtalk.handoff import card, sender  # noqa: E402

ADAPTER = "dingtalk"
_ID_RE = re.compile(r"^H-[A-Za-z0-9]{4,32}$")
_NESTED_KEYS = ("context", "value", "actionValue", "params", "cardPrivateData", "callbackData")
ANSWER_EVENT = "hitl_answer"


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
        if "event" in payload and payload["event"] != ANSWER_EVENT:
            raise ValueError(f"card action event {payload['event']!r} is not {ANSWER_EVENT!r}")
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


def _dws_bin(ctx: dict[str, Any] | None) -> str | None:
    """`outlet_settings.dingtalk.dws_bin`: the dws build to run (the `dws` on PATH may lack `notify`)."""
    value = ((ctx or {}).get("settings") or {}).get("dws_bin")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _send_text(item: dict[str, Any], owner: str, robot_code: str, run_cmd: Callable[..., Any] | None,
               dws_bin: str | None = None) -> dict[str, Any]:
    """Plain-text form of the item through the handoff sender, for when dws rejects the card spec."""
    draft = {"target_kind": "dm", "target": owner, "body": card.item_text(item),
             "title": _one_line_title(item)}
    return sender.send(draft, send_mode="bot", robot_code=robot_code, dws_bin=dws_bin,
                       **({"run_cmd": run_cmd} if run_cmd else {}))


def _one_line_title(item: dict[str, Any]) -> str:
    return card.item_card(item)["summary"]


def send(item: dict[str, Any], ctx: dict[str, Any], *, run_cmd: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Send the item to the owner as a card from the bot; returns a receipt and never raises.

    When dws rejects the spec (exit 3) the owner still gets the item as plain text, so a spec problem
    never loses a decision; the receipt then says `degraded: "text"`.
    """
    owner = _owner_id(ctx)
    if not owner:
        return {"ok": False, "error": "no owner DM address for this adapter"}
    try:
        robot_code = _bot_kwargs(ctx)["robot_code"]
        app_id = ((ctx or {}).get("settings") or {}).get("unified_app_id")
        try:
            res = sender.send_card(card.item_card(item), owner, robot_code,
                                   app_id.strip() if isinstance(app_id, str) and app_id.strip() else None,
                                   dws_bin=_dws_bin(ctx), **({"run_cmd": run_cmd} if run_cmd else {}))
        except sender.HandoffError as exc:
            if getattr(exc, "code", None) != "spec_rejected":
                raise
            res = {**_send_text(item, owner, robot_code, run_cmd, _dws_bin(ctx)), "delivered": "text"}
    except Exception as exc:  # noqa: BLE001 - failures are receipts, not crashes
        return {"ok": False, "error": str(exc)}
    receipt = {"ok": True, "external_ref": res.get("external_ref"), "delivered": res.get("delivered")}
    if res.get("delivered") != "card":
        # An unknown outcome counts as degraded too. TODO: a "degraded" receipt should not count as
        # delivered for G4 once core can re-send it as a card; until then the text message is final.
        receipt["degraded"] = "text"
    return receipt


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
