"""Channel port contract and outbound processing pipeline (standard library only)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol


@dataclass(frozen=True)
class InboundMessage:
    """Normalised message received from a messaging channel."""

    channel: str
    conversation_id: str
    conversation_type: str  # "direct" or "group"
    actor_id: str
    actor_slug: str
    message_id: str
    text: str
    is_owner: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OutboundResult:
    """Reply text after passing through the outbound pipeline."""

    text: str
    polished: bool = False
    redacted_kinds: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OutboundStep:
    """One named transform in an outbound pipeline."""

    name: str
    fn: Callable[[str, dict[str, Any]], tuple[str, dict[str, Any]] | str]
    optional: bool = False


class OutboundPipeline:
    """Runs outbound steps in order (for example: polish, then sanitize).

    Optional steps (such as prose polishing) fall back to the incoming text on
    error and record the failure name; mandatory steps (such as sanitization)
    always run and never silently skip on failure.
    """

    def __init__(self, steps: list[OutboundStep] | tuple[OutboundStep, ...] = ()) -> None:
        self.steps = tuple(steps)

    def run(self, draft: str, context: dict[str, Any] | None = None) -> OutboundResult:
        ctx = dict(context or {})
        text = draft
        polished = False
        redacted: list[str] = []
        errors: list[str] = []
        meta: dict[str, Any] = {}
        for step in self.steps:
            try:
                out = step.fn(text, ctx)
            except Exception as exc:  # noqa: BLE001 - optional steps must not drop replies
                if not step.optional:
                    raise
                errors.append(f"{step.name}: {exc}")
                continue
            if isinstance(out, tuple):
                new_text, info = out
            else:
                new_text, info = out, {}
            if isinstance(new_text, str):
                if step.optional:
                    if new_text:
                        if step.name == "polish" and new_text != text:
                            polished = True
                        text = new_text
                else:
                    text = new_text
            if info:
                if "redacted_kinds" in info:
                    redacted.extend(info["redacted_kinds"])
                meta[step.name] = info
        return OutboundResult(
            text=text,
            polished=polished,
            redacted_kinds=tuple(dict.fromkeys(redacted)),
            errors=tuple(errors),
            metadata=meta,
        )


class Channel(Protocol):
    """Protocol implemented by messaging channel adapters."""

    name: str

    def parse_inbound(self, payload: dict[str, Any]) -> InboundMessage: ...

    def prepare_outbound(self, draft: str, context: dict[str, Any] | None = None) -> OutboundResult: ...
