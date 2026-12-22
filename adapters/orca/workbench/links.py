"""Workbench link port: how to open a run's worktree, diff review, and cockpit in Orca.

Standard library only.

`open_with(run)` takes one run row of the `delivery.py status` snapshot and returns the links Orca
offers for it per `D-4904b03c`:
- Any run with a `worktree` (or `branch`) can be activated in Orca via `orca worktree activate`.
- When a run carries a `branch`, Orca also offers a diff-review action via
  `orca file open-changed --mode diff --worktree <selector> --focus`.
- When a run specifies `diff_file`, Orca offers a single-file diff action via `orca file diff`.
- When a run specifies `workbench_url`, Orca offers opening the shared Workbench cockpit in an
  Orca browser tab via `orca tab create`.
"""

from __future__ import annotations

import shlex

VALID_DIFF_MODES = ("edit", "diff", "both")


def _clean(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def worktree_selector(*, worktree: object = None, branch: object = None) -> str | None:
    """Build an Orca `--worktree` selector, preferring an explicit path over a branch name."""
    wt = _clean(worktree)
    if wt:
        return f"path:{wt}"
    br = _clean(branch)
    if br:
        return f"branch:{br}"
    return None


def activate_worktree_command(selector: str) -> str:
    """Command to activate a worktree in Orca (`orca worktree activate`)."""
    return f"orca worktree activate --worktree {shlex.quote(selector)}"


def open_changed_diff_command(selector: str, *, mode: str = "diff", focus: bool = True) -> str:
    """Command to open git-changed file diffs in Orca (`orca file open-changed`)."""
    if mode not in VALID_DIFF_MODES:
        raise ValueError(f"unsupported mode {mode!r}; expected one of {', '.join(VALID_DIFF_MODES)}")
    parts = ["orca", "file", "open-changed", "--mode", mode, "--worktree", selector]
    if focus:
        parts.append("--focus")
    return shlex.join(parts)


def open_file_diff_command(path: str, selector: str, *, staged: bool = False, focus: bool = True) -> str:
    """Command to open a single file diff in Orca (`orca file diff`)."""
    file_path = _clean(path)
    if not file_path:
        raise ValueError("path must be a non-empty string")
    parts = ["orca", "file", "diff", "--path", file_path]
    if staged:
        parts.append("--staged")
    parts.extend(["--worktree", selector])
    if focus:
        parts.append("--focus")
    return shlex.join(parts)


def open_cockpit_tab_command(url: str, *, selector: str | None = None, focus: bool = True) -> str:
    """Command to open the unified Workbench cockpit URL in an Orca browser tab."""
    target = _clean(url)
    if not target:
        raise ValueError("url must be a non-empty string")
    parts = ["orca", "tab", "create", "--url", target]
    if selector:
        parts.extend(["--worktree", selector])
    if focus:
        parts.append("--focus")
    return shlex.join(parts)


def open_with(run: dict) -> list[dict]:
    """Return Orca workbench deep-link actions for a single run row."""
    if not isinstance(run, dict):
        return []
    wt = _clean(run.get("worktree"))
    branch = _clean(run.get("branch"))
    selector = worktree_selector(worktree=wt, branch=branch)
    diff_file = _clean(run.get("diff_file"))
    workbench_url = _clean(run.get("workbench_url"))

    links: list[dict] = []
    if selector:
        links.append({
            "label": "open worktree in Orca",
            "command": activate_worktree_command(selector),
        })
        if branch:
            links.append({
                "label": "open diff in Orca",
                "command": open_changed_diff_command(selector, mode="diff", focus=True),
            })
        if diff_file:
            links.append({
                "label": "open file diff in Orca",
                "command": open_file_diff_command(diff_file, selector, focus=True),
            })
    if workbench_url:
        links.append({
            "label": "open workbench in Orca",
            "command": open_cockpit_tab_command(workbench_url, selector=selector, focus=True),
        })
    return links
