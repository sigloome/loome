"""Antigravity quota reader (`agy usage --json`), exposing `READER`."""

from .agy_usage import AgyUsageReader, READER

# Default pool entry merged by core's scheduling loader; `task_rank` orders pools per task type.
DEFAULT_POOLS = {
    "agy-gemini": {"host": "antigravity", "group": "Gemini Models",
                   "task_rank": {"implement": 3, "repro": 3, "review": 2, "research": 1, "chore": 2}},
}

__all__ = ["AgyUsageReader", "DEFAULT_POOLS", "READER"]
