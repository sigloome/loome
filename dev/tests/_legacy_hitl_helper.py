"""Shared legacy HITL test fixture helper for fail-closed open_item compatibility."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.handoff import hitl


def open_legacy_hitl(sr: Path, **kw: Any) -> dict[str, Any]:
    """Infer admission_class and work_item_id for legacy test fixtures calling hitl.open_item."""
    if not kw.get("admission_class"):
        if kw.get("hard_gate"):
            kw["admission_class"] = "hard_gate"
        elif (kw.get("origin") or {}).get("kind") == hitl.ORIGIN_NOTICE and (kw.get("choices") or []) == []:
            kw["admission_class"] = "notice"
        elif kw.get("human_review_required"):
            kw["admission_class"] = "explicit_review"
        elif kw.get("questions") is not None:
            kw["admission_class"] = "human_reply"
        else:
            kw["admission_class"] = "explicit_review"
            kw["human_review_required"] = True
    if kw["admission_class"] != "notice":
        orig = kw.get("origin") or {}
        kw.setdefault("work_item_id", orig.get("work_item") or orig.get("ref") or orig.get("run_id") or "WI-test")
    return hitl.open_item(sr, **kw)
