"""The agent CLI, its SDK and the pin in run/package.json must agree: the runners rely on that protocol.

run_matrix.py stops the batch on a mismatch and preflight.py reports it. Standard library only.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

RUN = Path(__file__).resolve().parent
PACKAGES = {"claude": "@anthropic-ai/claude-agent-sdk", "codex": "@openai/codex-sdk"}


def installed_sdk(agent, run=RUN, node_path=None):
    """(version or None, node_modules dir or None). The Codex runner reads only run/node_modules."""
    dirs = [Path(run) / "node_modules"]
    if agent == "claude":
        np = os.environ.get("NODE_PATH", "") if node_path is None else node_path
        dirs += [Path(p) for p in np.split(os.pathsep) if p]
    for d in dirs:
        try:
            return json.loads((d / PACKAGES[agent] / "package.json").read_text())["version"], str(d)
        except (OSError, ValueError, KeyError):
            continue
    return None, None


def pinned_sdk(agent, run=RUN):
    try:
        return json.loads((Path(run) / "package.json").read_text())["dependencies"][PACKAGES[agent]].lstrip("^~=")
    except (OSError, ValueError, KeyError):
        return None


def cli_version(agent, path=None):
    exe = shutil.which(agent, path=path)
    if not exe:
        return None
    try:
        p = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"\d+\.\d+\.\d+", p.stdout)
    return m.group(0) if m else None


def mismatch(agent, run=RUN, path=None, node_path=None):
    """None when CLI, installed SDK and pin agree, else what differs. Claude Code 2.1.N pairs with SDK
    0.3.N (same patch number); the Codex SDK has the CLI's own version."""
    cli, (sdk, _), pin = cli_version(agent, path), installed_sdk(agent, run, node_path), pinned_sdk(agent, run)
    detail = f"{agent} CLI {cli or 'not found'}, {PACKAGES[agent]} {sdk or 'not installed'}, pin {pin or 'missing'}"
    if not cli or not sdk or not pin or sdk != pin:
        return detail
    same = cli == sdk if agent == "codex" else cli.split(".")[2] == sdk.split(".")[2]
    return None if same else detail
