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
import re
import shlex
import shutil
import sys
import tempfile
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
# `mcp__<server>__<tool>`. Claude applies deny, then ask, then allow. Ask and deny git entries also get
# variants for global options before the subcommand (`-C`, `-c`, `--git-dir`, `--work-tree`,
# `--no-pager` …), which the word-prefix match would otherwise miss.


def render_permissions(policy: dict, ctx: dict) -> dict:
    """permissions.allow/ask/deny (and additionalDirectories) for settings.json."""
    out = {}
    for decision in ("allow", "ask", "deny"):
        rules = ["Bash(" + " ".join(words) + ":*)" for words in policy["commands"][decision]]
        if decision != "allow":
            # Claude matches the words as written, so `git push` misses `git -C <path> push` or
            # `git --git-dir=<dir> push`. A `*` may stand mid-rule and, with no space before it, inside a
            # word (docs, "Wildcard patterns"); every git global option starts with `-`, so `git -* push`
            # covers them all, in any number. Stricter rules only, so allow is unchanged; `*` may also
            # match a later ` push` (in a message, say), which costs only an extra prompt or a refusal.
            # The argument form ends in ` *`: after another `*`, a trailing `:*` is not a wildcard and the rule
            # matches nothing (seen in 2.1.347 and 2.1.351). ` *` matches the bare words only when it is the
            # rule's only wildcard, so the exact form (`git -* push --force`) is rendered as well.
            rules += [f"Bash(git -* {' '.join(words[1:])}{tail})"
                      for words in policy["commands"][decision] if words[0] == "git" and len(words) > 1
                      for tail in ("", " *")]
        rules += [f"mcp__{server}__{tool}" for server, tool in policy["tools"][decision]]
        # Edit rules cover every file-writing tool (Write, NotebookEdit too); `./` is the
        # session's current directory, the project, even from the user's settings file.
        # .claude/, .git/, .husky/ and .mcp.json still prompt: Claude protects them.
        rules += [f"Edit(./{pattern})" for _verb, pattern in policy.get("files", {}).get(decision, [])]
        if rules:
            out[decision] = rules
    if ctx["kind"] == "user":
        # The user install lives outside every project: without this, reading loome's
        # own skills and docs under it asks for permission in each session.
        out["additionalDirectories"] = [ctx["root"]]
        # Deny edits/writes to the secrets file without adding a Read(...) deny:
        # Claude Code turns Read(...) denies into Seatbelt denyRead rules, which
        # blocks sandboxed `loome doctor`, `status`, `secret check` and `secret-exec`.
        # Model reads of secrets.env are blocked by the built-in secret-guard hook.
        deny = out.setdefault("deny", [])
        deny.append(f"Edit(/{ctx['root']}/secrets.env)")
        if ctx["ref"].startswith("~/"):
            deny.append(f"Edit({ctx['ref']}/secrets.env)")
        # loome.json holds the owner's `push_branches` (core/delivery-workflow/branch_push.py): ask before edits.
        # Only where edits run without a question (the local environment); elsewhere every edit asks already.
        if policy.get("files", {}).get("ask"):
            out["ask"].append(f"Edit(/{ctx['root']}/config/loome.json)")
        # In the local environment only: sessions in a business repo read their project's
        # rules and docs without asking (read-only; the projects in `loome repos sync`'s map).
        reads = [f"Read(/{p}/**)" for p in _mapped_projects(Path(ctx["root"]))]
        if reads:
            out.setdefault("allow", []).extend(reads)
    return out


def _mapped_projects(root: Path) -> list[str]:
    try:
        env = json.loads((root / "local" / "environment.json").read_text(encoding="utf-8"))
        if env.get("env") != "local":
            return []
        projects = json.loads((root / "local" / "repos.json").read_text(encoding="utf-8"))["projects"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []
    home = Path(os.path.expanduser("~")).resolve()
    out = []
    for p, repos in projects.items():
        if not (isinstance(p, str) and p.startswith("/") and repos and Path(p).is_dir()):
            continue
        rp = Path(p).resolve()
        if rp == home or rp in home.parents or rp == Path("/"):
            continue  # a project at or above HOME would open ~/.ssh and the like to reads
        out.append(p)
    return sorted(out)


# --- environment posture (posture-host) -------------------------------------------
# install/loome_install/posture.py has the neutral form. Claude Code has no
# per-environment settings file, so the posture of the environment the last
# restore applied goes into the user's settings.json. Its sandbox has no single
# network switch (it allows domains one by one), so `network` is not rendered.

_MODE = {"ask": "default", "accept-edits": "acceptEdits", "bypass": "bypassPermissions"}
EXCLUDED = ["sandbox", "excludedCommands"]  # commands Claude runs outside its sandbox


def render_posture(posture: dict, env: str, ctx: dict) -> list:
    """(path, value) pairs for settings.json, and ("list", path, item) for list items."""
    out = []
    mode = posture.get("permission_mode")
    if mode:
        out.append((["permissions", "defaultMode"], _MODE[mode]))
        if mode == "bypass":
            # The mode is chosen on purpose here: no warning dialog at every start.
            out.append((["skipDangerousModePermissionPrompt"], True))
    if "sandbox" in posture:
        out.append((["sandbox", "enabled"], posture["sandbox"]))
    return out


# --- parallelism (parallelism-host) -----------------------------------------------
# Maps loome's `parallelism` (`max`, `conservative`, `off`) to Claude Code user
# settings: `max` enables Agent Teams (`CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1`
# and `teammateMode: "auto"`); `conservative` leaves defaults; `off` sets
# `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` (disables background fan-out while
# still permitting a single foreground Agent call).


def render_parallelism(level: str, ctx: dict) -> list:
    """(path, value) pairs for ~/.claude/settings.json."""
    if level == "max":
        return [
            (["env", "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"], "1"),
            (["teammateMode"], "auto"),
        ]
    if level == "off":
        return [(["env", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"], "1")]
    return []


def rule_key(rule) -> str:
    """One key for the spellings of the same rule: `Bash(x *)`, `Bash(x:*)` and `Bash(x*)` are
    one prefix rule, so loome never adds its own spelling next to the user's."""
    if isinstance(rule, str) and rule.startswith("Bash(") and rule.endswith(")"):
        if rule.endswith(":*)") and "*" in rule[:-3]:
            return json.dumps(["Bash", rule])  # matches nothing (render_permissions), so it stands for no other
        parsed = _parse_rule(rule)
        return json.dumps(["Bash", parsed["words"], parsed["prefix"]])
    return json.dumps(rule, sort_keys=True)


HOME_MARK = "{home}"  # the user's home directory in recorded host settings


def _home_values(value, to_mark: bool):
    """Strings with the home directory replaced by HOME_MARK (to_mark) or back."""
    home = str(Path.home())
    if isinstance(value, str):
        if not to_mark:
            return value.replace(HOME_MARK, home)
        # The home directory only as a whole path part: /Users/a, not the start of /Users/ab.
        return re.sub(re.escape(home) + r"(?=[/'\"\s]|$)", HOME_MARK, value)
    if isinstance(value, list):
        return [_home_values(v, to_mark) for v in value]
    if isinstance(value, dict):
        return {k: _home_values(v, to_mark) for k, v in value.items()}
    return value


def _platform_sandbox_paths(value):
    """Map macOS temp paths (`/private/tmp`, `/private/var/folders`) when rendering on non-macOS."""
    if sys.platform == "darwin" or not isinstance(value, list):
        return value
    out = []
    for item in value:
        if not isinstance(item, str):
            out.append(item)
            continue
        if item == "/private/tmp":
            mapped = tempfile.gettempdir()
            if mapped not in out:
                out.append(mapped)
        elif item.startswith("/private/") and not Path(item).exists():
            continue
        elif item not in out:
            out.append(item)
    return out


def render_host(host: dict, ctx: dict) -> list:
    """The user's own host settings recorded in the env repo (`hosts.claude-code` of
    environments/local.json): ("list", path, item) for each hook group and ("member", path,
    value) for each settings leaf, for settings.json."""
    out = []
    for hook in host.get("hooks") or []:
        out.append(("list", ["hooks", hook["event"]], _home_values(hook["group"], False)))

    def leaves(node, path):
        for k, v in sorted(node.items()):
            if isinstance(v, dict) and v:
                leaves(v, path + [k])
            elif path + [k] == EXCLUDED and isinstance(v, list):
                # Item by item, so it merges with what the user's list already holds.
                out.extend(("list", EXCLUDED, item) for item in _home_values(v, False))
            else:
                val = _home_values(v, False)
                if path == ["sandbox", "filesystem"] and k in ("allowWrite", "allowRead"):
                    val = _platform_sandbox_paths(val)
                out.append(("member", path + [k], val))
    leaves(host.get("settings") or {}, [])
    return out


_SHELL_BUILTINS = {"[", "if", "for", "while", "case", "cd", "export", "exec", "true", "false"}


def _missing_hook_targets(command: str) -> list[str]:
    """Check whether a non-loome hook command's executable (or absolute script path) is missing."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return []
    if not tokens:
        return []
    first = os.path.expanduser(os.path.expandvars(tokens[0]))
    if first in _SHELL_BUILTINS or "=" in tokens[0]:
        return []
    missing: list[str] = []
    if "/" in first:
        if not Path(first).exists():
            missing.append(first)
    elif shutil.which(first) is None:
        missing.append(first)
    # Also check an immediate absolute script argument (e.g. `node /home/u/.ext-suite/bin/entry.mjs`).
    for tok in tokens[1:3]:
        if tok.startswith("-"):
            continue
        cand = os.path.expanduser(os.path.expandvars(tok))
        if os.path.isabs(cand) and not Path(cand).exists() and cand not in missing:
            missing.append(cand)
        break
    return missing


def doctor_warnings(ctx: dict, is_ours) -> list[str]:
    """Host-specific warnings for doctor: missing `claude` CLI and missing user hook executables."""
    if ctx["kind"] != "user":
        return []
    out: list[str] = []
    if shutil.which("claude") is None:
        out.append("host CLI not found on PATH: claude (config written; install the CLI to use it)")
    settings_path = _config_dir() / "settings.json"
    if not settings_path.is_file():
        return out
    try:
        hooks = (json.loads(settings_path.read_text(encoding="utf-8")).get("hooks") or {})
    except (OSError, ValueError, AttributeError):
        return out
    if not isinstance(hooks, dict):
        return out
    for event, groups in sorted(hooks.items()):
        for group in groups if isinstance(groups, list) else []:
            if not isinstance(group, dict) or is_ours(group):
                continue
            for handler in group.get("hooks") or []:
                cmd = handler.get("command") if isinstance(handler, dict) else None
                if not isinstance(cmd, str):
                    continue
                missing = _missing_hook_targets(cmd)
                if missing:
                    out.append(f"Claude Code hook {event} references missing executable/script: "
                               f"{', '.join(missing)} (install the tool or update the hook in your env repo)")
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


# --- migrate config: read a repo's existing Claude Code config ---------------------
# Neutral items for install/loome_install/migrate.py. Values are passed through as
# read; migrate decides what is a secret and never writes one.

_SETTINGS = ((".claude/settings.json", "project"), (".claude/settings.local.json", "local"))
# settings.json keys that are the machine's or the session's, not the project's.
_MACHINE_KEYS = {"enabledMcpjsonServers", "disabledMcpjsonServers", "enableAllProjectMcpServers",
                 "env", "apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "model",
                 "outputStyle", "statusLine", "sandbox"}


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path.name}: invalid JSON ({exc})") from None
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: must be an object")
    return data


def _parse_rule(rule: str) -> dict:
    if rule.startswith("Bash(") and rule.endswith(")"):
        body, prefix = rule[5:-1].strip(), False
        for tail in (":*", " *", "*"):
            if body.endswith(tail):
                body, prefix = body[: -len(tail)].rstrip(), True
                break
        return {"kind": "command", "words": body.split(), "prefix": prefix}
    parts = rule.split("__")
    if parts[0] == "mcp" and len(parts) in (2, 3) and all(parts[1:]):
        return {"kind": "tool", "server": parts[1], "tool": parts[2] if len(parts) == 3 else "*"}
    return {"kind": "other"}


def migrate_read(repo: str) -> dict:
    base = Path(repo)
    # CLAUDE.md: the instructions file this host reads when there is no AGENTS.md.
    out = {"rules": [], "servers": {}, "hooks": [], "notes": [], "instructions": ["CLAUDE.md"]}
    for rel, layer in _SETTINGS:
        path = base / rel
        if not path.is_file():
            continue
        data = _read_json(path)
        perms = data.get("permissions") or {}
        if not isinstance(perms, dict):
            raise ValueError(f"{rel}: 'permissions' must be an object")
        for decision in ("allow", "ask", "deny"):
            rules = perms.get(decision) or []
            if not isinstance(rules, list):
                raise ValueError(f"{rel}: permissions.{decision} must be a list")
            for rule in rules:
                if isinstance(rule, str):
                    out["rules"].append(dict(_parse_rule(rule), source=rel, layer=layer,
                                             decision=decision, text=rule))
        for key in sorted(set(perms) - {"allow", "ask", "deny"}):
            if key == "defaultMode":
                # The person's own posture: it belongs in the env repo, not in the project.
                out["notes"].append({"source": rel, "item": f"permissions.{key}", "layer": "person",
                                     "why": "the permission mode belongs in your env repo's "
                                            "environments/local.json posture (loome migrate user)"})
                continue
            out["notes"].append({"source": rel, "item": f"permissions.{key}", "layer": "machine",
                                 "why": "extra directories and the like belong to the "
                                        "environment profile or the machine"})
        hooks = data.get("hooks") or {}
        if not isinstance(hooks, dict):
            raise ValueError(f"{rel}: 'hooks' must be an object")
        for event, groups in sorted(hooks.items()):
            for group in groups if isinstance(groups, list) else []:
                for hook in (group.get("hooks") or []) if isinstance(group, dict) else []:
                    if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                        # Paths relative to the repo: Claude's project-dir variable dropped.
                        command = re.sub(r'"?\$\{?CLAUDE_PROJECT_DIR\}?/', '"', hook["command"])
                        out["hooks"].append({"source": rel, "event": event, "command": command})
        for key in sorted(set(data) - {"permissions", "hooks", "$schema"}):
            machine = key in _MACHINE_KEYS or layer == "local"
            out["notes"].append({"source": rel, "item": key,
                                 "layer": "machine" if machine else "dropped",
                                 "why": "machine or session setting" if machine
                                 else "no loome form for this host setting"})
    mcp = base / ".mcp.json"
    if mcp.is_file():
        servers = _read_json(mcp).get("mcpServers") or {}
        if not isinstance(servers, dict):
            raise ValueError(".mcp.json: 'mcpServers' must be an object")
        for name, s in sorted(servers.items()):
            if not isinstance(s, dict):
                continue
            decl = {k: s[k] for k in ("command", "args", "env", "url", "headers", "cwd") if k in s}
            decl["dropped_keys"] = sorted(set(s) - set(decl) - {"type"})
            decl["source"] = ".mcp.json"
            out["servers"][name] = decl
    return out


# --- migrate user: read the user's own Claude Code config ----------------------------
# ~/.claude/settings.json (or $CLAUDE_CONFIG_DIR/settings.json) and the user-level
# "mcpServers" of ~/.claude.json. defaultMode, sandbox.enabled become posture keys
# (see core/environments/README.md); loome's own rendered entries are skipped.

_MODES = {"default": "ask", "acceptEdits": "accept-edits", "bypassPermissions": "bypass"}


def _config_dir() -> Path:
    value = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(value).expanduser().resolve() if value else Path.home().resolve() / ".claude"


def migrate_read_user(ctx: dict) -> dict:
    out = {"rules": [], "servers": {}, "hooks": [], "notes": [], "posture": {}, "posture_rank": 0,
           "host": {}}
    label = "$CLAUDE_CONFIG_DIR" if os.environ.get("CLAUDE_CONFIG_DIR") else "~/.claude"
    rel = f"{label}/settings.json"
    path = _config_dir() / "settings.json"
    if path.is_file():
        data = _read_json(path)
        perms = data.get("permissions") or {}
        if not isinstance(perms, dict):
            raise ValueError(f"{rel}: 'permissions' must be an object")
        # What loome's own user install renders (render_permissions) is not the user's
        # (including legacy Read(...) denies from older installs before secret-guard).
        own = {
            f"Edit(/{ctx['root']}/secrets.env)", f"Edit({ctx['ref']}/secrets.env)",
            f"Read(/{ctx['root']}/secrets.env)", f"Read({ctx['ref']}/secrets.env)",
        }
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
            key = json.dumps([str(path.resolve()), keys])
            return key in owned and owned[key] == value

        mode = perms.get("defaultMode")
        if mode is not None and loome_wrote(["permissions", "defaultMode"], mode):
            mode = None  # the environment's posture as loome rendered it, not the user's
        if mode is not None:
            if mode in _MODES:
                out["posture"]["permission_mode"] = _MODES[mode]
            else:
                out["notes"].append({"source": rel, "item": "permissions.defaultMode",
                                     "layer": "dropped", "why": "no loome posture for this mode"})
        for key in sorted(set(perms) - {"allow", "ask", "deny", "defaultMode"}):
            if key == "additionalDirectories" and perms[key] == [ctx["root"]]:
                continue  # loome's own
            out["notes"].append({"source": rel, "item": f"permissions.{key}", "layer": "machine",
                                 "why": "paths and the like stay on this machine"})
        sandbox = data.get("sandbox")
        if sandbox is not None:
            if not isinstance(sandbox, dict):
                raise ValueError(f"{rel}: 'sandbox' must be an object")
            if isinstance(sandbox.get("enabled"), bool) and \
                    not loome_wrote(["sandbox", "enabled"], sandbox["enabled"]):
                out["posture"]["sandbox"] = sandbox["enabled"]
            # The rest of the sandbox settings are the user's own, kept as they are, except the
            # excludedCommands items an older loome added by itself (until 2026-12-16).
            rest = {k: v for k, v in sorted(sandbox.items()) if k != "enabled"}
            sync = f"python3 {ctx['ref']}/install/loome.py sync"
            loome_excluded = {sync, f"{sync} *"} & ctx["loome_rules"].get(str(path.resolve()), set())
            # Restore also owns the items it rendered from the user's own list: those stay theirs.
            theirs = ((ctx["hosts"].get("claude-code") or {}).get("settings") or {}).get("sandbox") or {}
            loome_excluded -= {c for c in theirs.get(EXCLUDED[1]) or [] if isinstance(c, str)}
            if isinstance(rest.get(EXCLUDED[1]), list) and loome_excluded:
                rest[EXCLUDED[1]] = [
                    c for c in rest[EXCLUDED[1]] if not (isinstance(c, str) and c in loome_excluded)
                ]
                if not rest[EXCLUDED[1]]:
                    del rest[EXCLUDED[1]]
            if rest:
                out["host"].setdefault("settings", {})["sandbox"] = _home_values(rest, True)
        hooks = data.get("hooks") or {}
        if not isinstance(hooks, dict):
            raise ValueError(f"{rel}: 'hooks' must be an object")
        for event, groups in sorted(hooks.items()):
            for group in groups if isinstance(groups, list) else []:
                cmds = [h.get("command") for h in (group.get("hooks") or [])
                        if isinstance(h, dict)] if isinstance(group, dict) else []
                if not cmds or not all(isinstance(c, str) for c in cmds):
                    out["notes"].append({"source": rel, "item": f"hooks.{event}", "layer": "dropped",
                                         "why": "a hook group without a command"})
                    continue
                loome_refs = (ctx["ref"], ctx["root"], "$HOME/.loome", "${HOME}/.loome", "~/.loome")
                if any(any(ref in c for ref in loome_refs) for c in cmds):
                    continue  # loome's own hook (or a user extension it renders)
                # Recorded as it is (by command, never run): restore renders it back.
                out["host"].setdefault("hooks", []).append(
                    {"event": event, "group": _home_values(group, True)})
        for key in sorted(set(data) - {"permissions", "sandbox", "hooks", "$schema"}):
            if loome_wrote([key], data[key]):
                continue
            if isinstance(data[key], dict) and data[key] and all(
                    loome_wrote([key, k], v) for k, v in data[key].items()):
                continue
            if key == "skipDangerousModePermissionPrompt":
                out["notes"].append({"source": rel, "item": key, "layer": "machine",
                                     "why": "the host's own acknowledgement of its bypass warning; "
                                            "stays on this machine"})
            else:
                out["notes"].append({"source": rel, "item": key, "layer": "machine",
                                     "why": "machine or session setting"})
    state = _state_file()
    if state.is_file():
        servers = _read_json(state).get("mcpServers") or {}
        if not isinstance(servers, dict):
            raise ValueError(f"{state.name}: 'mcpServers' must be an object")
        for name, s in sorted(servers.items()):
            if not isinstance(s, dict) or owns_mcp(s, ctx):
                continue
            decl = {k: s[k] for k in ("command", "args", "env", "url", "headers", "cwd") if k in s}
            decl["dropped_keys"] = sorted(set(s) - set(decl) - {"type"})
            decl["source"] = f"{state.name} (user)"
            out["servers"][name] = decl
    return out
