#!/usr/bin/env python3
"""Session-start hook: put loome's always-on rules into the agent's context.

Reads the host's hook JSON on stdin (only `hook_event_name` is used) and prints
`hookSpecificOutput.additionalContext` with the "Always-on rules" section of
core/router.md in this install, its links made absolute, plus a pointer to
the router and the full rules. Hosts call it on session start, and Claude Code
also after compaction (SessionStart with source "compact"), so the rules come
back once the earlier context is summarised.

Never blocks: when the router or its section is missing, it exits 0 silently.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
ROUTER = CORE / "router.md"
SECTION = "## Always-on rules"


def rules_text(core: Path = CORE) -> str | None:
    router = core / "router.md"
    try:
        text = router.read_text(encoding="utf-8")
    except OSError:
        return None
    start = text.find("\n" + SECTION + "\n")
    if start < 0:
        return None
    body = text[start + len(SECTION) + 2:]
    end = body.find("\n## ")
    body = (body if end < 0 else body[:end]).strip()
    # Links in the router are relative to it; the context has no base path.
    body = re.sub(r"\]\((?!https?:|#|/)([^)\s]+)\)",
                  lambda m: f"]({(router.parent / m.group(1)).as_posix()})", body)
    root = core.parent.as_posix()
    return (f"loome always-on rules (from {router.as_posix()}). `<loome>` is {root}. "
            f"Read the router for the skill table and names; the full rules are in "
            f"{(core / 'rules').as_posix()}/.\n\n{body}\n")


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    text = rules_text()
    if not text:
        return 0
    event = payload.get("hook_event_name") if isinstance(payload, dict) else None
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": event if isinstance(event, str) and event else "SessionStart",
        "additionalContext": text,
    }}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
