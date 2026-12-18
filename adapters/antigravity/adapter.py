"""Antigravity adapter module: hooks, stdio MCP servers, CLI permissions/posture/trust, migration.

Loaded by install (pointers.py) through the "module" key of this package's
pointers.json. Standard library only; no imports from install/ or other
adapters.

Verified against Antigravity App 2.36.0 and agy CLI 1.5.20 (see README.md and
capability-map.md):
  - Shared by App and CLI: ~/.gemini/config/{skills,hooks.json,mcp_config.json},
    ~/.gemini/AGENTS.md, and workspace .agents/{skills,hooks.json,mcp_config.json}.
  - CLI-only: ~/.gemini/antigravity-cli/settings.json (permissions, posture,
    trustedWorkspaces). App settings live in ~/.gemini/config/config.json, which
    the Language Server owns and must not be hand-edited.
  - Hooks use a named top-level object ("loome") with flat handler lists on
    SessionStart/PreInvocation/Stop and grouped {matcher, hooks} lists on
    PreToolUse/PostToolUse, and run via adapters/antigravity/hook_bridge.py to
    translate camelCase payloads.
  - Stdio MCP servers start through `loome.py secret-exec`. HTTP servers are
    skipped because Antigravity has no dynamic headersHelper (doctor warns).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path


def _launcher(ctx: dict) -> tuple[str, list[str]]:
    return "python3", [f"{ctx['root']}/install/loome.py"]


# --- hooks --------------------------------------------------------------------
# Antigravity tool names differ from Claude Code / Codex, and non-tool events
# (SessionStart, Stop) take flat handler objects rather than {matcher, hooks}.

_GROUPED_EVENTS = {"PreToolUse", "PostToolUse"}
_FALLBACK_OUTPUT = {
    "PreToolUse": '{"decision":"allow"}',
    "Stop": '{"decision":"stop"}',
}
_TOOL_MAP = {
    "Bash": ("run_command",),
    "Write": ("write_to_file", "write_file"),
    "Edit": ("replace_file_content", "edit_file"),
    "MultiEdit": ("multi_replace_file_content",),
    "Read": ("view_file", "read_file"),
    "AskUserQuestion": ("ask_question",),
}


def _translate_matcher(matcher: str) -> str:
    out: list[str] = []
    for part in matcher.split("|"):
        token = part.strip()
        if not token:
            continue
        for mapped in _TOOL_MAP.get(token, (token,)):
            if mapped not in out:
                out.append(mapped)
    return "|".join(out) if out else "*"


def render_hook(hook: dict, event: str, ctx: dict) -> dict:
    """One hooks.json entry under loome.<event>, bridged through hook_bridge.py."""
    ref = ctx["ref"]
    # hook_bridge.py exports LOOME_ROOT from its own resolved path so repo-install
    # inner commands do not re-evaluate `git rev-parse` inside a tool Cwd outside the repo.
    inner = hook["command"].replace("{loome}", "$LOOME_ROOT").replace("{host}", ctx.get("host_name", "antigravity"))
    bridge = f"{ref}/adapters/antigravity/hook_bridge.py"
    fallback = _FALLBACK_OUTPUT.get(event, "{}")
    # The built-in judge only blocks via JSON. User Stop hooks may also use exit 2.
    mode = "stop-judge" if hook.get("id") == "stop-judge" else hook["event"]
    command = (f'f="{bridge}"; [ -f "$f" ] || {{ printf \'{fallback}\\n\'; exit 0; }}; '
               f'exec python3 "$f" {mode} -- {shlex.quote(inner)}')
    handler: dict = {"type": "command", "command": command}
    if "timeout" in hook:
        handler["timeout"] = hook["timeout"]
    if event in _GROUPED_EVENTS:
        matcher = _translate_matcher(hook["matcher"]) if hook.get("matcher") else "*"
        return {"matcher": matcher, "hooks": [handler]}
    return handler


def hook_links(hooks_file: str, ctx: dict) -> list[tuple[str, str]]:
    """Mirror ~/.gemini/config/hooks.json into existing T3 Code Antigravity provider configs.

    T3 Code runs Antigravity ACP with an isolated userdata directory under
    ~/.t3/userdata/providers/antigravity/<hash>/config/ (where skills and mcp_config.json
    are symlinked to ~/.gemini/config/, while hooks.json may be absent). Mirroring only
    existing real provider config directories ensures SessionStart, PreToolUse and Stop
    hooks fire in T3 Code sessions without creating ~/.t3 on machines that do not use it.
    """
    if ctx["kind"] != "user":
        return []
    host = Path(ctx["host"])
    cur = host
    for part in (".t3", "userdata", "providers", "antigravity"):
        cur = cur / part
        if cur.is_symlink() or not cur.is_dir():
            return []
    target = str(host / hooks_file)
    out: list[tuple[str, str]] = []
    try:
        entries = sorted(cur.iterdir())
    except OSError:
        return []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        cfg = entry / "config"
        if cfg.is_symlink() or not cfg.is_dir():
            continue
        out.append(((cfg / "hooks.json").relative_to(host).as_posix(), target))
    return out


# --- MCP servers --------------------------------------------------------------
# Stdio servers go through loome.py secret-exec; HTTP servers are skipped because
# Antigravity has no headersHelper for runtime secret delivery and no safe
# stateless ownership marker for bare serverUrl entries.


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
    entry: dict = {"command": command, "args": args}
    if literal:
        entry["env"] = literal
    return entry


def render_mcp(servers: dict, ctx: dict) -> dict:
    """mcpServers members for mcp_config.json (stdio servers only)."""
    return {name: _stdio(decl, ctx) for name, decl in servers.items() if "command" in decl}


def owns_mcp(entry: dict, ctx: dict) -> bool:
    """True only for entries started through this install's secret-exec launcher."""
    command, lead = _launcher(ctx)
    args = entry.get("args")
    return (entry.get("command") == command and isinstance(args, list)
            and args[: len(lead) + 1] == [*lead, "secret-exec"])


# --- permissions (CLI settings.json, user scope) ------------------------------
# Format: command(<words>), mcp(<server>/<tool>), read_file(<path>), write_file(<path>).
# Deny > Ask > Allow. The git ask/deny rules get no global-option variants here (Claude does): command() matches leading words with no documented wildcard. Workspace edits are auto-allowed and Antigravity file rules
# take directory/file paths rather than gitignore globs, so policy["files"] is not rendered.


def render_permissions(policy: dict, ctx: dict) -> dict:
    """permissions.allow/ask/deny for ~/.gemini/antigravity-cli/settings.json."""
    out: dict = {}
    for decision in ("allow", "ask", "deny"):
        rules = ["command(" + " ".join(words) + ")" for words in policy["commands"][decision]]
        rules += [f"mcp({server}/{tool})" for server, tool in policy["tools"][decision]]
        if rules:
            out[decision] = rules
    if ctx["kind"] == "user":
        allow = out.setdefault("allow", [])
        deny = out.setdefault("deny", [])
        # Reading loome's skills and docs under ~/.loome works without prompting and
        # mounts ~/.loome read-only in the CLI sandbox, except secrets.env (Deny > Allow).
        allow.append(f"read_file({ctx['root']})")
        deny.append(f"read_file({ctx['root']}/secrets.env)")
        if ctx.get("may_loosen"):
            if ctx.get("state_dir"):
                allow.append(f"write_file({ctx['state_dir']}/data)")
            for proj in ctx.get("mapped_projects") or []:
                allow.append(f"read_file({proj})")
    return out


def rule_key(rule) -> str:
    """Normalize whitespace in command(...) rules so duplicate spellings are not added."""
    if isinstance(rule, str) and rule.startswith("command(") and rule.endswith(")"):
        body = rule[8:-1].strip()
        if not body.startswith("regex:"):
            return json.dumps(["command", body.split()])
    return json.dumps(rule, sort_keys=True)


# --- environment posture (CLI settings.json, user scope) ----------------------
# agy normalizes settings.json at startup and strips keys equal to their defaults
# (toolPermission: "request-review", enableTerminalSandbox: false), so only
# non-default values are written. Outbound sandbox network is per-domain (read_url),
# so `network` is not rendered.


def render_posture(posture: dict, env: str, ctx: dict) -> list:
    """(path, value) pairs for ~/.gemini/antigravity-cli/settings.json."""
    out = []
    mode = posture.get("permission_mode")
    if mode == "bypass":
        out.append((["toolPermission"], "always-proceed"))
    elif mode == "accept-edits":
        out.append((["agentMode"], "accept-edits"))
    if posture.get("sandbox") is True:
        out.append((["enableTerminalSandbox"], True))
    return out


# --- restore: project trust (CLI settings.json) -------------------------------


def _cli_settings_path() -> Path:
    return Path(os.path.expanduser("~")).resolve() / ".gemini" / "antigravity-cli" / "settings.json"


_LOOME_CLI_KEYS = {"permissions", "toolPermission", "agentMode", "enableTerminalSandbox"}


def trust_project(clone: str, servers: list[str], ctx: dict) -> list[str]:
    """Add a restored clone to trustedWorkspaces in ~/.gemini/antigravity-cli/settings.json."""
    path = _cli_settings_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}") if path.is_file() else {}
    except ValueError as exc:
        return [f"{path}: not valid JSON ({exc}); project trust for {clone} not written"]
    if not isinstance(data, dict):
        return [f"{path}: unexpected layout; project trust for {clone} not written"]
    trusted = data.get("trustedWorkspaces")
    if trusted is None:
        trusted = []
    if not isinstance(trusted, list):
        return [f"{path}: trustedWorkspaces is not a list; left as it is"]
    if clone in trusted:
        return []
    updated = [*trusted, clone]
    if "trustedWorkspaces" in data:
        data["trustedWorkspaces"] = updated
    else:
        # Place trustedWorkspaces before loome-managed keys so subsequent stateless pointer
        # reapplies (which delete and re-add those keys) keep the file byte-identical.
        reordered = {}
        inserted = False
        for k, v in data.items():
            if not inserted and k in _LOOME_CLI_KEYS:
                reordered["trustedWorkspaces"] = updated
                inserted = True
            reordered[k] = v
        if not inserted:
            reordered["trustedWorkspaces"] = updated
        data = reordered
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.loome-tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return []


def trust_record(clone: str) -> dict:
    """Path-independent trust state of a clone, for loome fingerprint."""
    try:
        data = json.loads(_cli_settings_path().read_text(encoding="utf-8"))
        trusted = data.get("trustedWorkspaces")
    except (OSError, ValueError, AttributeError):
        return {}
    return {"trusted": True} if isinstance(trusted, list) and clone in trusted else {}


# --- doctor warnings ----------------------------------------------------------


def doctor_warnings(ctx: dict, is_ours) -> list[str]:
    """Things Antigravity cannot render or that should be ignored; do not fail doctor."""
    out = []
    conn = Path(ctx["root"]) / "config" / "connectors.json"
    if conn.is_file():
        try:
            servers = (json.loads(conn.read_text(encoding="utf-8")) or {}).get("servers") or {}
        except (OSError, ValueError, AttributeError):
            servers = {}
        skipped = sorted(name for name, decl in servers.items()
                         if isinstance(decl, dict) and "url" in decl and "command" not in decl)
        if skipped:
            out.append("Antigravity skipped HTTP MCP server(s) " + ", ".join(skipped)
                       + " (Antigravity has no dynamic headersHelper; configure HTTP/OAuth "
                         "servers in Antigravity directly if needed)")
    if ctx["kind"] != "user":
        mcp = Path(ctx["host"]) / ".agents" / "mcp_config.json"
        if mcp.is_file() and subprocess.run(
                ["git", "-C", ctx["host"], "check-ignore", "-q", ".agents/mcp_config.json"],
                capture_output=True).returncode != 0:
            out.append(".agents/mcp_config.json is generated per clone (absolute paths) and should "
                       "be git-ignored, not committed")
    return out


# --- migrate config / migrate user --------------------------------------------


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path.name}: invalid JSON ({exc})") from None
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: must be an object")
    return data


def _read_mcp_file(path: Path, source: str, ctx: dict | None = None) -> dict:
    servers = _read_json(path).get("mcpServers") or {}
    if not isinstance(servers, dict):
        raise ValueError(f"{source}: 'mcpServers' must be an object")
    out = {}
    for name, s in sorted(servers.items()):
        if not isinstance(s, dict) or (ctx is not None and owns_mcp(s, ctx)):
            continue
        decl: dict = {k: s[k] for k in ("command", "args", "env", "headers", "cwd") if k in s}
        url = s.get("serverUrl") or s.get("url")
        if url is not None:
            decl["url"] = url
        used = {"command", "args", "env", "headers", "cwd", "serverUrl", "url"}
        decl["dropped_keys"] = sorted(set(s) - used)
        decl["source"] = source
        out[name] = decl
    return out


def _read_hooks_file(path: Path, source: str) -> list[dict]:
    data = _read_json(path)
    out = []
    for _hook_name, events in sorted(data.items()):
        if not isinstance(events, dict):
            continue
        for event, entries in sorted(events.items()):
            if not isinstance(entries, list):
                continue
            for item in entries:
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get("command"), str):
                    out.append({"source": source, "event": event, "command": item["command"]})
                for sub in item.get("hooks") or []:
                    if isinstance(sub, dict) and isinstance(sub.get("command"), str):
                        out.append({"source": source, "event": event, "command": sub["command"]})
    return out


def _parse_rule(rule: str) -> dict:
    m = re.fullmatch(r"([a-z_]+)\((.*)\)", rule)
    if not m:
        return {"kind": "other"}
    action, target = m.group(1), m.group(2).strip()
    if action == "command" and target and not target.startswith("regex:") and target != "*":
        return {"kind": "command", "words": target.split(), "prefix": True}
    if action == "mcp" and "/" in target:
        server, tool = target.split("/", 1)
        if server and tool:
            return {"kind": "tool", "server": server, "tool": tool}
    return {"kind": "other"}


def migrate_read(repo: str) -> dict:
    base = Path(repo)
    out: dict = {"rules": [], "servers": {}, "hooks": [], "notes": [], "instructions": ["GEMINI.md"]}
    mcp = base / ".agents" / "mcp_config.json"
    if mcp.is_file():
        out["servers"] = _read_mcp_file(mcp, ".agents/mcp_config.json")
    hooks = base / ".agents" / "hooks.json"
    if hooks.is_file():
        out["hooks"] = _read_hooks_file(hooks, ".agents/hooks.json")
    return out


def migrate_read_user(ctx: dict) -> dict:
    out: dict = {"rules": [], "servers": {}, "hooks": [], "notes": [], "posture": {}, "posture_rank": 2}
    settings = _cli_settings_path()
    rel = "~/.gemini/antigravity-cli/settings.json"
    if settings.is_file():
        data = _read_json(settings)
        perms = data.get("permissions") or {}
        if not isinstance(perms, dict):
            raise ValueError(f"{rel}: 'permissions' must be an object")
        # Skip loome's built-in root rules and any rules loome itself wrote into CLI
        # settings.json (from ctx["loome_rules"]), mirroring Codex skipping loome.rules:
        # user-written rules (pre-init or added later) are never recorded there and still
        # migrate/sync, while loome-rendered copies do not mask removals in another host.
        own = {
            f"read_file({ctx['root']})",
            f"read_file({ctx['root']}/secrets.env)",
        } | (ctx.get("loome_rules") or {}).get(str(settings.resolve()), set())
        for decision in ("allow", "ask", "deny"):
            rules = perms.get(decision) or []
            if not isinstance(rules, list):
                raise ValueError(f"{rel}: permissions.{decision} must be a list")
            for rule in rules:
                if isinstance(rule, str) and rule not in own:
                    out["rules"].append(dict(_parse_rule(rule), source=rel, layer="user",
                                             decision=decision, text=rule))
        owned = ctx.get("loome_values") or {}

        def loome_wrote(keys: list, value) -> bool:
            key = json.dumps([str(settings.resolve()), keys])
            return key in owned and owned[key] == value

        tp = data.get("toolPermission")
        if tp is not None and not loome_wrote(["toolPermission"], tp):
            if tp == "always-proceed":
                out["posture"]["permission_mode"] = "bypass"
            elif tp == "request-review":
                out["posture"]["permission_mode"] = "ask"
            else:
                out["notes"].append({"source": rel, "item": f"toolPermission = {tp!r}",
                                     "layer": "dropped",
                                     "why": "no loome posture for this value"})
        am = data.get("agentMode")
        if am is not None and not loome_wrote(["agentMode"], am):
            if am == "accept-edits" and "permission_mode" not in out["posture"]:
                out["posture"]["permission_mode"] = "accept-edits"
            elif am not in ("", "auto", "accept-edits"):
                out["notes"].append({"source": rel, "item": f"agentMode = {am!r}",
                                     "layer": "machine",
                                     "why": "session execution mode stays on this machine"})
        sb = data.get("enableTerminalSandbox")
        if isinstance(sb, bool) and not loome_wrote(["enableTerminalSandbox"], sb):
            out["posture"]["sandbox"] = sb
        for key in sorted(set(data) - {"permissions", "toolPermission", "agentMode",
                                       "enableTerminalSandbox", "$schema"}):
            out["notes"].append({"source": rel, "item": key, "layer": "machine",
                                 "why": "CLI preference or trust list stays on this machine"})
    mcp = Path(os.path.expanduser("~")).resolve() / ".gemini" / "config" / "mcp_config.json"
    if mcp.is_file():
        out["servers"] = _read_mcp_file(mcp, "~/.gemini/config/mcp_config.json", ctx)
    return out
