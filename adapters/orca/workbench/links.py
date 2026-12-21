"""Workbench link port: how to open a run's worktree in Orca (standard library only).

`open_with(run)` takes one run row of the `delivery.py status` snapshot and returns the links Orca
offers for it. Any run with a `worktree` can be activated in Orca via `orca worktree activate`.
"""

from __future__ import annotations

import shlex


def open_with(run: dict) -> list[dict]:
    worktree = run.get("worktree")
    if not isinstance(worktree, str) or not worktree.strip():
        return []
    cmd = f"orca worktree activate --worktree {shlex.quote(f'path:{worktree.strip()}')}"
    return [{"label": "open worktree in Orca", "command": cmd}]
