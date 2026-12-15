"""Claude Code quota reader package; exposes `READER` for `core.runner.quota.discover_readers`."""

from .claude_quota import ClaudeQuotaReader

READER = ClaudeQuotaReader()

# Default pool entry merged by core's scheduling loader; `task_rank` orders pools per task type.
DEFAULT_POOLS = {
    "claude": {"host": "claude-code", "primary": True, "reserve_weekly": 0.05,
               "task_rank": {"implement": 1, "repro": 1, "review": 3, "research": 3, "chore": 3}},
}

__all__ = ["DEFAULT_POOLS", "READER", "ClaudeQuotaReader"]
