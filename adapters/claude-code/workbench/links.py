"""Workbench link port: how to open a Claude Code run's session (standard library only).

`open_with(run)` takes one run row of the `delivery.py status` snapshot and returns the links this host
offers for it; it answers only for its own host. Sessions are kept per working directory, so the command
changes into the run's worktree first.
"""

from __future__ import annotations

import shlex

HOST = "claude-code"


def open_with(run: dict) -> list[dict]:
    session = run.get("session_id")
    if run.get("host") != HOST or not session:
        return []
    cd = f"cd {shlex.quote(run['worktree'])} && " if run.get("worktree") else ""
    resume = f"claude --resume {shlex.quote(session)}"
    return [{"label": "resume in terminal", "command": cd + resume},
            {"label": "resume in the desktop app", "command": cd + resume + " --desktop"}]
