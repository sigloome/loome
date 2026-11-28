#!/usr/bin/env python3
"""Session-start hook: put loome's always-on rules into the agent's context.

Reads the host's hook JSON on stdin (`hook_event_name` and `cwd`) and prints
`hookSpecificOutput.additionalContext` with the "Always-on rules" section of
core/router.md in this install, its links made absolute, plus a pointer to
the router and the full rules. Hosts call it on session start, and Claude Code
also after compaction (SessionStart with source "compact"), so the rules come
back once the earlier context is summarised.

Inside a repo that has its own repo-level install, a user install's hook
prints nothing: the repo install's hook injects that install's rules, so the
session gets one copy and one <loome>.

The user's own rule extensions (in the user install's person layer, minus
those the project at cwd denies) follow as "Personal rules"; see
install/loome_install/extensions.py.

Never blocks: when the router or its section is missing, it exits 0 silently.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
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


def repo_install_elsewhere(cwd: str | None, core: Path = CORE) -> bool:
    """True when cwd's repo has its own install and this hook is not it.

    The router says <loome> is the repo install inside such a repo, and that
    install registers its own session-start hook, so this one stays quiet.
    """
    try:
        proc = subprocess.run(["git", "-C", cwd or ".", "rev-parse", "--show-toplevel"],
                              capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    repo_root = Path(proc.stdout.strip()) / ".loome"
    if not (repo_root / "install-ledger.json").is_file():
        return False
    return repo_root.resolve() != core.parent


def personal_rules(cwd: str | None) -> str | None:
    """The user's own rule extensions (in the user install, whichever install runs
    this hook), minus those the project at cwd denies. Never raises."""
    user_root = Path(os.path.expanduser("~")) / ".loome"
    try:
        sys.path.insert(0, str(user_root / "install"))
        from loome_install import extensions  # noqa: PLC0415
        return extensions.rules_text(user_root, cwd or os.getcwd())
    except Exception:  # noqa: BLE001 - a broken person layer must not block sessions
        return None
    finally:
        sys.path.pop(0)


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    if repo_install_elsewhere(cwd):
        return 0
    text = rules_text()
    own = personal_rules(cwd)
    if own:
        text = f"{text}\n{own}" if text else own
    if not text:
        return 0
    event = payload.get("hook_event_name")
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": event if isinstance(event, str) and event else "SessionStart",
        "additionalContext": text,
    }}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
