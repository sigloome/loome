"""Codex adapter module: renders MCP servers for config.toml, recognises them, checks hook trust.

Loaded by install (pointers.py) through the "module" key of this package's
pointers.json. Standard library only; no imports from install/ or other
adapters.

Why every server goes through a loome launcher (all verified on codex-cli
0.163.0, see README.md):
  - Codex does not expand ${VAR} or $VAR in args, env or url; the server gets
    a cleared environment (a fixed whitelist + env_vars + env). The launcher
    `loome.py secret-exec` hands each server only its own secrets.
  - Codex rewrites config.toml with its own writer and drops comments and
    unknown keys, so a comment-delimited block or a marker key does not
    survive. The launcher command does, and owns_mcp() recognises loome's
    tables by it alone (not by any path mentioned elsewhere in the table).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tomllib
from pathlib import Path

# config.toml is generated per machine and clone and never committed
# (docs/decisions.md 2026-11-28), so its launcher is an absolute path in both
# scopes. A relative one would break: Codex starts servers and header helpers
# in the session cwd, and `git rev-parse` there may name another (nested) repo.


def _launcher(ctx: dict) -> tuple[str, list[str]]:
    """(command, leading args) that run the install's loome.py with extra args."""
    return "python3", [f"{ctx['root']}/install/loome.py"]


def _helper_base(ctx: dict) -> str:
    """Start of the http_headers_helper shell command."""
    return "python3 " + shlex.quote(f"{ctx['root']}/install/loome.py") + " secret-headers"


def _stdio(decl: dict, ctx: dict) -> dict:
    command, lead = _launcher(ctx)
    args = [*lead, "secret-exec"]
    literal, names = {}, set()
    for var, item in decl.get("env", {}).items():
        if "secret" in item:
            names.add(item["secret"])
            args += [var] if var == item["secret"] else ["--env", f"{var}={item['secret']}"]
        else:
            literal[var] = item["value"]
    if "cwd" in decl:
        # Not the table's cwd: the launcher itself must start where Codex puts it.
        args += ["--cwd", decl["cwd"]]
    args += ["--", decl["command"], *decl.get("args", [])]
    table = {"command": command, "args": args}
    if names:
        # Fallback only: Codex forwards these from its own environment; the
        # launcher prefers ~/.loome/secrets.env or another configured store.
        table["env_vars"] = sorted(names)
    if literal:
        table["env"] = literal
    return table


def _http(decl: dict, ctx: dict) -> dict:
    # Secrets go only through the helper: an unset bearer_token_env_var stops
    # Codex from contacting the server at all, helper included (verified).
    parts = [_helper_base(ctx)]
    if decl.get("bearer_secret"):
        parts.append("--bearer " + shlex.quote(decl["bearer_secret"]))
    literal = {}
    for header, item in decl.get("headers", {}).items():
        if "secret" in item:
            parts.append("--header " + shlex.quote(f"{header}={item['secret']}"))
        else:
            literal[header] = item["value"]
    table = {"url": decl["url"], "http_headers_helper": " ".join(parts)}
    if literal:
        table["http_headers"] = literal
    return table


def render_mcp(servers: dict, ctx: dict) -> dict:
    """[mcp_servers.<name>] tables for config.toml, one per declared server."""
    return {name: (_stdio(decl, ctx) if "command" in decl else _http(decl, ctx))
            for name, decl in servers.items()}


def owns_mcp(table: dict, ctx: dict) -> bool:
    """True only for tables started through this install's launcher or helper."""
    command, lead = _launcher(ctx)
    args = table.get("args")
    if table.get("command") == command and isinstance(args, list):
        if args[: len(lead) + 1] == [*lead, "secret-exec"]:
            return True
    helper = table.get("http_headers_helper")
    base = _helper_base(ctx)
    return isinstance(helper, str) and (helper == base or helper.startswith(base + " "))


# --- doctor -----------------------------------------------------------------

_EVENT_LABEL = re.compile(r"(?<!^)(?=[A-Z])")


def _codex_home() -> Path:
    value = os.environ.get("CODEX_HOME")
    return Path(value).expanduser().resolve() if value else Path.home().resolve() / ".codex"


def _load_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except tomllib.TOMLDecodeError:
        return {}


def doctor_warnings(ctx: dict, is_ours) -> list[str]:
    """Things Codex will not use until the user acts; they do not fail doctor."""
    out = []
    home = _codex_home()
    user_cfg = _load_toml(home / "config.toml")
    if ctx["kind"] == "user":
        hooks_file = home / "hooks.json"
    else:
        hooks_file = Path(ctx["host"]) / ".codex" / "hooks.json"
        cfg = Path(ctx["host"]) / ".codex" / "config.toml"
        if cfg.is_file() and subprocess.run(
                ["git", "-C", ctx["host"], "check-ignore", "-q", ".codex/config.toml"],
                capture_output=True).returncode != 0:
            out.append(".codex/config.toml is generated per clone (absolute paths) and should "
                       "be git-ignored, not committed")
        project = (user_cfg.get("projects") or {}).get(ctx["host"]) or {}
        if project.get("trust_level") != "trusted" and (Path(ctx["host"]) / ".codex").is_dir():
            out.append(f"Codex ignores {ctx['host']}/.codex/ until the project is trusted "
                       "(Codex asks on first start in the repo)")
    try:
        hooks = json.loads(hooks_file.read_text(encoding="utf-8")).get("hooks", {})
    except (OSError, ValueError, AttributeError):
        hooks = {}
    state = (user_cfg.get("hooks") or {}).get("state") or {}
    pending = []
    for event, groups in sorted(hooks.items()) if isinstance(hooks, dict) else []:
        label = _EVENT_LABEL.sub("_", event).lower()
        for gi, group in enumerate(groups if isinstance(groups, list) else []):
            if not is_ours(group):
                continue
            for hi, _handler in enumerate(group.get("hooks", [])):
                key = f"{hooks_file}:{label}:{gi}:{hi}"
                if not (state.get(key) or {}).get("trusted_hash"):
                    pending.append(f"{event}[{gi}]")
    if pending:
        out.append("Codex runs loome hooks only after you trust them (in Codex: /hooks): "
                   + ", ".join(pending) + f" in {hooks_file}")
    return out
