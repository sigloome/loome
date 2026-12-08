"""HITL item -> shared owner-card spec for DingTalk (requirement IN-9691ebe6).

`item_card(item)` builds the spec dict that `dws dev connect notify` validates and renders
(contract: dingtalk-bot-client `docs/owner-card.md`, spec `v: 1`). This module only builds
data; the card and its text form are rendered by `dws`, so no user-visible layout lives here.

Owner-visible text is Chinese. loome core stays generic and English, so this adapter maps, by
`hitl_type`: the category, the labels of loome's fixed autopilot choices, the fixed titles the
autopilot opens (`autopilot.py`), and the fixed lines (deadline, how to answer by text). Free-text
bodies are passed through as written.

Python standard library only.
"""

from __future__ import annotations

import re
from typing import Any

SPEC_VERSION = 1
SUMMARY_MAX, BODY_MAX, FACT_VALUE_MAX, LABEL_MAX = 40, 6000, 200, 12
ACTIONS_MAX, CONTEXT_VALUE_MAX, HINT_MAX = 6, 1024, 80

CATEGORY = {
    "clarification": "待你确认",
    "triage_decision": "待你决定",
    "code_review": "待你评审",
    "permission_admin": "需要你处理",
    "outbound_confirm": "待你确认发送",
    "acceptance_release": "待你验收",
}

# Labels of the choices loome itself opens (autopilot gates and intake decisions). The callback
# always carries the original choice; only the button label is translated. Other choices show as is.
CHOICE_LABEL = {
    "accept": "接受", "rework": "返工", "keep waiting": "继续等待", "do not": "不要", "noted": "知道了",
    "decline": "拒绝", "defer": "推迟", "duplicate": "重复", "needs_info": "待补充",
}

# Fixed English titles the autopilot opens, per hitl_type: (pattern, Chinese template).
TITLE_TEMPLATES: dict[str, tuple[tuple[re.Pattern[str], str], ...]] = {
    "permission_admin": (
        (re.compile(r"^Run (?P<ref>.+) needs a person \((?P<code>.+)\)$"), "任务 {ref} 需要人工处理（{code}）"),
        (re.compile(r"^Run (?P<ref>.+): (?P<n>\d+) denied request\(s\)$"), "任务 {ref}：{n} 项请求被拒绝"),
        (re.compile(r"^Item (?P<ref>.+) cannot be prepared \((?P<code>.+)\)$"), "条目 {ref} 无法准备（{code}）"),
    ),
    "acceptance_release": (
        (re.compile(r"^Branch ready for (?P<ref>.+)$"), "{ref} 的分支已就绪，待验收"),
    ),
    "triage_decision": (
        (re.compile(r"^Bug (?P<ref>.+) was not reproduced automatically$"), "Bug {ref} 未能自动复现"),
    ),
}

_HEADING = re.compile(r"(?m)^#{1,6}[ \t]+")


def _clamp(text: Any, limit: int) -> str:
    s = str(text or "")
    return s if len(s) <= limit else s[:max(limit - 1, 0)] + "…"


def _one_line(text: Any) -> str:
    return " ".join(str(text or "").split())


def _title(item: dict[str, Any]) -> str:
    title = _one_line(item.get("title"))
    for pattern, template in TITLE_TEMPLATES.get(item.get("hitl_type") or "", ()):
        m = pattern.match(title)
        if m:
            title = template.format(**m.groupdict())
            break
    return _clamp(title.rstrip("。"), SUMMARY_MAX)


def _answer_hint(item: dict[str, Any]) -> str:
    what = "选项" if item.get("choices") else "你的回答"
    return _clamp(f"也可以回复「{item['id']} {what}」", HINT_MAX)


def _choice_actions(item: dict[str, Any]) -> list[dict[str, Any]]:
    actions = []
    for choice in item.get("choices") or []:
        recommended = choice == item.get("recommended")
        label = CHOICE_LABEL.get(choice, choice)
        if recommended:
            label = _clamp(label, LABEL_MAX - 3) + "（建议）"
        actions.append({
            "label": _clamp(label, LABEL_MAX), "event": "hitl_answer",
            "context": {"hitl_id": item["id"], "choice": _clamp(choice, CONTEXT_VALUE_MAX)},
            "style": "primary" if recommended else "default",
            "text": _clamp(f"/answer {item['id']} {choice}", 500),
        })
    return actions[:ACTIONS_MAX]


def _quick_actions(item: dict[str, Any]) -> list[dict[str, Any]]:
    """A quick reply is a `reply` action: tapping it sends its text to the bot like a typed message.

    A text that cannot fit a context value is left out rather than cut (a cut reply would mislead);
    the body still tells the owner how to answer by typing.
    """
    actions = []
    for q in item.get("quick_replies") or []:
        text = str(q.get("text") or "")
        if not text or len(text) > CONTEXT_VALUE_MAX:
            continue
        actions.append({"label": _clamp(_one_line(q.get("label")), LABEL_MAX), "event": "reply",
                        "context": {"text": text}, "style": "default", "text": text})
    return actions[:ACTIONS_MAX]


def item_card(item: dict[str, Any]) -> dict[str, Any]:
    """The card spec for one HITL item (pure; every field is clamped to the contract limits)."""
    spec: dict[str, Any] = {"v": SPEC_VERSION}
    category = CATEGORY.get(item.get("hitl_type") or "")
    if category:
        spec["category"] = category
    spec["summary"] = _title(item)
    body = _HEADING.sub("", str(item.get("body") or "").strip())
    if body:
        spec["body"] = _clamp(body, BODY_MAX)
    if item.get("deadline"):
        spec["facts"] = [{"key": "截止", "value": _clamp(_one_line(item["deadline"]), FACT_VALUE_MAX)}]
    quick = _quick_actions(item) if item.get("quick_replies") else []
    actions = quick or _choice_actions(item)
    if actions:
        spec["actions"] = actions
    if not item.get("quick_replies"):
        spec["footer"] = {"hint": _answer_hint(item)}
    return spec
