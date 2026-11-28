"""Claude Code adapter module: renders MCP servers for ~/.claude.json and .mcp.json.

Loaded by install (pointers.py) through the "module" key of this package's
pointers.json. Standard library only; no imports from install/ or other
adapters.

Verified on Claude Code 2.1.332 (see README.md):
  - User-scope servers live under "mcpServers" in ~/.claude.json, or in
    $CLAUDE_CONFIG_DIR/.claude.json when that is set; project-scope servers
    in <repo>/.mcp.json. `claude mcp add` writes type, command, args and env
    for a stdio server, so loome writes the same keys and Claude's own
    rewrites leave them as they are.
  - stdio servers inherit Claude's whole environment. Secrets therefore go
    through the launcher `loome.py secret-exec`, which hands each server only
    its own; the env resolver is the fallback, so no ${NAME} is written.
  - HTTP servers take a `headersHelper` command that prints JSON headers.
    Every loome HTTP server gets one (it prints {} without secrets), which is
    also how owns_mcp() recognises it.

Both files are generated per machine and clone and never committed, so the
launcher is an absolute path in both scopes.
"""

from __future__ import annotations

import json
import os
import shlex
from pathlib import Path


def _launcher(ctx: dict) -> tuple[str, list[str]]:
    return "python3", [f"{ctx['root']}/install/loome.py"]


def _helper_base(ctx: dict) -> str:
    return "python3 " + shlex.quote(f"{ctx['root']}/install/loome.py") + " secret-headers"


def _stdio(decl: dict, ctx: dict) -> dict:
    command, lead = _launcher(ctx)
    args = [*lead, "secret-exec"]
    literal = {}
    for var, item in decl.get("env", {}).items():
        if "secret" in item:
            args += [var] if var == item["secret"] else ["--env", f"{var}={item['secret']}"]
        else:
            literal[var] = item["value"]
    if "cwd" in decl:
        args += ["--cwd", decl["cwd"]]
    args += ["--", decl["command"], *decl.get("args", [])]
    return {"type": "stdio", "command": command, "args": args, "env": literal}


def _http(decl: dict, ctx: dict) -> dict:
    parts = [_helper_base(ctx)]
    if decl.get("bearer_secret"):
        parts.append("--bearer " + shlex.quote(decl["bearer_secret"]))
    literal = {}
    for header, item in decl.get("headers", {}).items():
        if "secret" in item:
            parts.append("--header " + shlex.quote(f"{header}={item['secret']}"))
        else:
            literal[header] = item["value"]
    return {"type": "http", "url": decl["url"], "headers": literal,
            "headersHelper": " ".join(parts)}


def render_mcp(servers: dict, ctx: dict) -> dict:
    """One "mcpServers" member per declared server."""
    return {name: (_stdio(decl, ctx) if "command" in decl else _http(decl, ctx))
            for name, decl in servers.items()}


def owns_mcp(entry: dict, ctx: dict) -> bool:
    """True only for entries started through this install's launcher or helper."""
    command, lead = _launcher(ctx)
    args = entry.get("args")
    if entry.get("command") == command and isinstance(args, list):
        if args[: len(lead) + 1] == [*lead, "secret-exec"]:
            return True
    helper = entry.get("headersHelper")
    base = _helper_base(ctx)
    return isinstance(helper, str) and (helper == base or helper.startswith(base + " "))


# --- permissions ------------------------------------------------------------------
# A command prefix becomes `Bash(<words>:*)`, which matches the command alone and
# with any arguments (the same as `Bash(<words> *)`); a tool becomes
# `mcp__<server>__<tool>`. Claude applies deny, then ask, then allow.


def render_permissions(policy: dict, ctx: dict) -> dict:
    """permissions.allow/ask/deny (and additionalDirectories) for settings.json."""
    out = {}
    for decision in ("allow", "ask", "deny"):
        rules = ["Bash(" + " ".join(words) + ":*)" for words in policy["commands"][decision]]
        rules += [f"mcp__{server}__{tool}" for server, tool in policy["tools"][decision]]
        if rules:
            out[decision] = rules
    if ctx["kind"] == "user":
        # The user install lives outside every project: without this, reading loome's
        # own skills and docs under it asks for permission in each session.
        out["additionalDirectories"] = [ctx["root"]]
        # ...but never the secrets file kept in it ("//" marks an absolute path; the
        # ~ form also covers reads through a symlinked ~/.loome).
        deny = out.setdefault("deny", [])
        deny.append(f"Read(/{ctx['root']}/secrets.env)")
        if ctx["ref"].startswith("~/"):
            deny.append(f"Read({ctx['ref']}/secrets.env)")
    return out


# --- restore: project trust (machine layer) ------------------------------------


def _state_file() -> Path:
    value = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(value).expanduser().resolve() if value else Path.home().resolve()
    return base / ".claude.json"


def trust_project(clone: str, servers: list[str], ctx: dict) -> list[str]:
    """Trust a restored clone and enable the .mcp.json servers loome rendered for it.

    Sets projects[<clone>].hasTrustDialogAccepted and adds the server names to
    enabledMcpjsonServers in ~/.claude.json (or $CLAUDE_CONFIG_DIR/.claude.json).
    Names the user disabled (disabledMcpjsonServers) stay disabled. Returns notes.
    """
    path = _state_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}") if path.is_file() else {}
    except ValueError as exc:
        return [f"{path}: not valid JSON ({exc}); project trust for {clone} not written"]
    if not isinstance(data, dict) or not isinstance(data.setdefault("projects", {}), dict):
        return [f"{path}: unexpected layout; project trust for {clone} not written"]
    project = data["projects"].setdefault(clone, {})
    if not isinstance(project, dict):
        return [f"{path}: projects[{clone!r}] is not an object; left as it is"]
    before = json.dumps(project, sort_keys=True)
    project["hasTrustDialogAccepted"] = True
    disabled = set(project.get("disabledMcpjsonServers") or [])
    enabled = list(project.get("enabledMcpjsonServers") or [])
    enabled += [n for n in sorted(servers) if n not in enabled and n not in disabled]
    if enabled:
        project["enabledMcpjsonServers"] = enabled
    notes = [f"{clone}: .mcp.json server {n!r} stays disabled (disabledMcpjsonServers)"
             for n in sorted(servers) if n in disabled]
    if json.dumps(project, sort_keys=True) == before:
        return notes
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.loome-tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return notes


def trust_record(clone: str) -> dict:
    """The trust state of a clone, for the fingerprint."""
    try:
        project = (json.loads(_state_file().read_text(encoding="utf-8")).get("projects") or {}).get(clone)
    except (OSError, ValueError, AttributeError):
        return {}
    keys = ("hasTrustDialogAccepted", "enabledMcpjsonServers", "disabledMcpjsonServers")
    return {k: project[k] for k in keys if k in project} if isinstance(project, dict) else {}
