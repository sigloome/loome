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

import hashlib
import json
import os
import re
import shlex
import shutil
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


# --- permissions ------------------------------------------------------------------
# The git ask/deny rules get no global-option variants here (Claude does): prefix_rule matches whole
# tokens with no wildcard, so `git -C <path> push` or `git --git-dir=<dir> push` is not matched.
# Command prefixes become Starlark prefix_rule()s in rules/loome.rules; Codex's
# decisions are allow / prompt / forbidden, and the strictest matching rule wins.
# A Codex "allow" runs the command outside the sandbox without asking
# (learn.chatgpt.com/docs/agent-configuration/rules), which is broader than the
# policy's "run without asking": inside the sandbox Codex does not ask anyway.
# So only loome's own commands (its launcher and its delivery/store CLI, as
# `python3 -B <loome>/core/delivery-workflow/delivery.py`) are rendered as
# allow; ask and deny rules are rendered in full. Tool rules are not rendered: they name MCP tools,
# whose approval Codex keeps per server, not in rules files.

_CODEX_DECISION = {"allow": "allow", "ask": "prompt", "deny": "forbidden"}
# The store CLI's subcommands that only read or write loome's own records. Any
# other (test run executes project commands; data merge/import write records
# from arbitrary files; --db/--config before the subcommand pick another store or
# config) is never a Codex allow, whichever layer asks for it: a repo install's
# project layer is committed by the project. (`data add --data @file` reads a
# file, which the sandbox allows anyway.) Known gap: a repo install's project
# layer can still allow the record writes listed here.
_STORE_COMMANDS = {("config",), ("pipeline", "status"), ("tasks",), ("test", "status"), ("test", "policy"),
                   ("test", "trigger"),
                   ("data", "q"), ("data", "get"), ("data", "history"), ("data", "add"),
                   ("data", "update"), ("data", "link"), ("data", "unlink"),
                   ("work-item", "list"), ("work-item", "show"), ("work-item", "add"), ("work-item", "decide"),
                   ("work-item", "edit"), ("work-item", "repro"), ("work-item", "start"),
                   ("work-item", "apply-rules"), ("signals", "group"), ("signals", "import"),
                   ("signals", "prune"), ("checks", "add"), ("checks", "transition"),
                   ("checks", "sync"), ("checks", "select"), ("feedback", "reconcile"),
                   ("feedback", "draft")}


def _own_store_command(words: list[str], store: list[str]) -> bool:
    rest = tuple(words[3:])
    return words[:3] == store and any(rest[:len(c)] == c for c in _STORE_COMMANDS)


def render_permissions(policy: dict, ctx: dict) -> list[str]:
    """The lines of rules/loome.rules (after the loome header)."""
    launcher = ["python3", f"{ctx['ref']}/install/loome.py"]
    store = ["python3", "-B", f"{ctx['ref']}/core/delivery-workflow/delivery.py"]
    lines = []
    for decision in ("allow", "ask", "deny"):
        # No file rules: Codex's workspace sandbox already lets edits in the project through.
        for words in policy["commands"][decision]:
            if decision == "allow" and words[:2] != launcher and not _own_store_command(words, store):
                continue
            pattern = ", ".join(json.dumps(w) for w in words)
            lines.append(f"prefix_rule(pattern=[{pattern}], decision=\"{_CODEX_DECISION[decision]}\")")
    return lines


# --- hook trust ---------------------------------------------------------------
# Codex runs a hook only when the user's config.toml holds
# [hooks.state."<hooks file>:<event label>:<group>:<handler>"] with a
# trusted_hash equal to the hook's current hash. Reimplemented from codex-rs
# 0.163 (hooks/src/engine/discovery.rs hook_hash, config/src/fingerprint.rs
# version_for_toml, hooks/src/events/common.rs matcher_pattern_for_event) and
# verified by running real Codex without --dangerously-bypass-hook-trust.

_LABELS = {
    "SessionStart": "session_start", "SessionEnd": "session_end",
    "PreToolUse": "pre_tool_use", "PostToolUse": "post_tool_use",
    "UserPromptSubmit": "user_prompt_submit", "Stop": "stop",
    "PermissionRequest": "permission_request", "PreCompact": "pre_compact",
    "PostCompact": "post_compact", "SubagentStart": "subagent_start",
    "SubagentStop": "subagent_stop", "Interrupt": "interrupt",
    "PreModelRequest": "pre_model_request", "PostModelRequest": "post_model_request",
}
_EVENTS = {v: k for k, v in _LABELS.items()}
# Events whose matcher Codex ignores, so the hash leaves it out.
_NO_MATCHER = {"UserPromptSubmit", "Stop", "Interrupt", "PreModelRequest", "PostModelRequest"}


def _timeout(event: str, value) -> int:
    if event in ("SessionEnd", "Interrupt"):
        return max(1, min(3, value if value is not None else 1))
    return max(1, value if value is not None else 600)


def hook_hash(event: str, group: dict, handler: dict) -> str:
    """Codex's trust hash for one command handler of a matcher group."""
    normalized = {"type": "command", "command": handler["command"],
                  "timeout": _timeout(event, handler.get("timeout")),
                  "async": bool(handler.get("async", False))}
    for src, dst in (("statusMessage", "statusMessage"), ("onFailure", "onFailure"),
                     ("additionalContextLimit", "additionalContextLimit")):
        if handler.get(src) is not None:
            normalized[dst] = handler[src]
    identity = {"event_name": _LABELS[event], "hooks": [normalized]}
    matcher = None if event in _NO_MATCHER else group.get("matcher")
    if matcher is not None:
        identity["matcher"] = matcher
    data = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(data.encode("utf-8")).hexdigest()


def trust_config(ctx: dict) -> str:
    """Trust is read from the user's config.toml only, for every scope."""
    return str(_codex_home() / "config.toml")


def trust_entry(event: str, group_index: int, handler_index: int, group: dict,
                hooks_file: str) -> tuple[str, dict]:
    key = f"{hooks_file}:{_LABELS[event]}:{group_index}:{handler_index}"
    return key, {"trusted_hash": hook_hash(event, group, group["hooks"][handler_index])}


def parse_trust_key(key: str, hooks_file: str):
    """(event, group, handler) for a key of hooks_file, else None."""
    prefix = hooks_file + ":"
    if not key.startswith(prefix):
        return None
    parts = key[len(prefix):].split(":")
    if len(parts) != 3 or parts[0] not in _EVENTS or not all(p.isdigit() for p in parts[1:]):
        return None
    return _EVENTS[parts[0]], int(parts[1]), int(parts[2])


# --- doctor -----------------------------------------------------------------

_EVENT_LABEL = re.compile(r"(?<!^)(?=[A-Z])")


def _codex_home() -> Path:
    value = os.environ.get("CODEX_HOME")
    return Path(value).expanduser().resolve() if value else Path.home().resolve() / ".codex"


def _key_home() -> Path:
    """$CODEX_HOME as Codex spells it in hook trust keys.

    Codex canonicalizes a set CODEX_HOME but uses $HOME/.codex as given
    (no symlink resolution) when it is unset, e.g. /tmp vs /private/tmp.
    """
    value = os.environ.get("CODEX_HOME")
    if value:
        return Path(value).expanduser().resolve()
    return Path(os.environ.get("HOME") or str(Path.home())) / ".codex"


def trust_hooks_path(ctx: dict) -> str:
    """The hooks.json path string Codex puts in this install's trust keys."""
    if ctx["kind"] == "user":
        return str(_key_home() / "hooks.json")
    return str(Path(ctx["host"]) / ".codex" / "hooks.json")


def _load_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except tomllib.TOMLDecodeError:
        return {}


def _untrusted_hooks(ctx: dict, is_ours) -> tuple[list[str], Path]:
    """Return (untrusted hook labels, hooks_file path) for loome's own hooks in Codex."""
    home = _codex_home()
    user_cfg = _load_toml(home / "config.toml")
    hooks_file = Path(trust_hooks_path(ctx))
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
            for hi, handler in enumerate(group.get("hooks", [])):
                key = f"{hooks_file}:{label}:{gi}:{hi}"
                stored = (state.get(key) or {}).get("trusted_hash")
                if event not in _LABELS or stored != hook_hash(event, group, handler):
                    pending.append(f"{event}[{gi}]")
    return pending, hooks_file


def hooks_trusted(ctx: dict, is_ours) -> tuple[bool, str]:
    """Whether every loome hook in Codex is trusted (for doctor's live/degraded check)."""
    if ctx["kind"] != "user":
        user_cfg = _load_toml(_codex_home() / "config.toml")
        project = (user_cfg.get("projects") or {}).get(ctx["host"]) or {}
        if project.get("trust_level") != "trusted" and (Path(ctx["host"]) / ".codex").is_dir():
            return False, "project not trusted"
    pending, _ = _untrusted_hooks(ctx, is_ours)
    if pending:
        return False, "hooks not trusted"
    return True, ""


def doctor_warnings(ctx: dict, is_ours) -> list[str]:
    """Things Codex will not use until the user acts; they do not fail doctor."""
    out = []
    if ctx["kind"] == "user" and shutil.which("codex") is None:
        out.append("host CLI not found on PATH: codex (config written; install the CLI to use it)")
    home = _codex_home()
    user_cfg = _load_toml(home / "config.toml")
    if ctx["kind"] != "user":
        cfg = Path(ctx["host"]) / ".codex" / "config.toml"
        if cfg.is_file() and subprocess.run(
                ["git", "-C", ctx["host"], "-c", "core.fsmonitor=false",
                 "-c", "core.hooksPath=/dev/null", "-c", "diff.external=",
                 "-c", "core.pager=cat", "check-ignore", "-q", "--no-index",
                 ".codex/config.toml"],
                capture_output=True).returncode != 0:
            out.append(".codex/config.toml is generated per clone (absolute paths) and should "
                       "be git-ignored, not committed")
        project = (user_cfg.get("projects") or {}).get(ctx["host"]) or {}
        if project.get("trust_level") != "trusted" and (Path(ctx["host"]) / ".codex").is_dir():
            out.append(f"Codex ignores {ctx['host']}/.codex/ until the project is trusted "
                       "(Codex asks on first start in the repo)")
    pending, hooks_file = _untrusted_hooks(ctx, is_ours)
    if pending:
        out.append("Codex will not run these loome hooks: no trust record matches "
                   "(reinstall, or trust them in Codex with /hooks): "
                   + ", ".join(pending) + f" in {hooks_file}")
    return out


# --- environment posture (posture-host) -------------------------------------------
# install/loome_install/posture.py has the neutral form. Codex takes an
# environment as a profile file, $CODEX_HOME/<env>.config.toml, chosen with
# `codex -p <env>` (docs/decisions.md 2026-11-28: a [profiles.x] table failed to
# load in 0.163.0). accept-edits has no Codex mode of its own: inside the
# workspace sandbox Codex edits without asking, so it maps to on-request.


def render_posture(posture: dict, env: str, ctx: dict) -> dict:
    """The settings of <env>.config.toml, as TOML values (empty: no file).

    Where the environment may loosen (ctx["may_loosen"], the `local` one), loome's
    state directory is a writable root of the workspace sandbox: an allow rule does
    not take a command out of Codex's sandbox, so record writes to the store under
    it would otherwise fail and ask for escalation (docs/decisions.md 2026-11-29).
    """
    out: dict = {}
    mode = posture.get("permission_mode")
    if mode:
        out["approval_policy"] = "never" if mode == "bypass" else "on-request"
    if "sandbox" in posture:
        out["sandbox_mode"] = "workspace-write" if posture["sandbox"] else "danger-full-access"
    table: dict = {}
    if ctx.get("may_loosen") and ctx.get("state_dir"):
        table["writable_roots"] = [f"{ctx['state_dir']}/data"]
    if "network" in posture:
        table["network_access"] = posture["network"]
    if table:
        out["sandbox_workspace_write"] = table
    return out


# --- parallelism (parallelism-host) -----------------------------------------------
# Verified on codex-cli 0.163.0 (`codex debug prompt-input` + `codex features list`):
# `agents.max_concurrent_threads_per_session` caps spawned child threads (excluding
# root); `off` sets 1 so single-subagent delegation still works without fan-out.


def render_parallelism(level: str, ctx: dict) -> list:
    """(path, value) pairs for $CODEX_HOME/config.toml."""
    if level == "max":
        return [
            (["features", "multi_agent"], True),
            (["agents", "max_concurrent_threads_per_session"], 6),
            (["agents", "max_depth"], 1),
        ]
    if level == "conservative":
        return [
            (["features", "multi_agent"], True),
            (["agents", "max_concurrent_threads_per_session"], 2),
            (["agents", "max_depth"], 1),
        ]
    return [
        (["agents", "max_concurrent_threads_per_session"], 1),
        (["agents", "max_depth"], 1),
    ]


# --- restore: project trust (machine layer) ------------------------------------


def trust_project(clone: str, servers: list[str], ctx: dict) -> list[str]:
    """Trust a restored clone so Codex loads its .codex/ (docs/decisions.md 2026-11-28).

    Appends [projects."<clone>"] trust_level = "trusted" to the user's config.toml
    when the project has no entry. An entry the user set to anything else is
    left alone and reported. Returns notes for the restore report.
    """
    path = _codex_home() / "config.toml"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return [f"{path}: not valid TOML ({exc}); project trust for {clone} not written"]
    current = (data.get("projects") or {}).get(clone)
    if isinstance(current, dict) and current.get("trust_level") == "trusted":
        return []
    if current is not None:
        return [f"{path}: [projects.{json.dumps(clone)}] is set by you "
                f"(trust_level={current.get('trust_level')!r}); left as it is"]
    if text and not text.endswith("\n"):
        text += "\n"
    new = text + ("\n" if text else "") + f"[projects.{json.dumps(clone)}]\ntrust_level = \"trusted\"\n"
    try:
        tomllib.loads(new)  # never write a file Codex cannot read
    except tomllib.TOMLDecodeError:
        return [f"{path}: adding [projects.{json.dumps(clone)}] would not be valid TOML "
                "(is `projects` an inline table?); trust the project in Codex by hand"]
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    tmp = path.with_name(f".{path.name}.loome-tmp")
    tmp.write_text(new, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return []


def trust_record(clone: str) -> dict:
    """The trust state of a clone, for the fingerprint."""
    project = (_load_toml(_codex_home() / "config.toml").get("projects") or {}).get(clone)
    return {"trust_level": project.get("trust_level")} if isinstance(project, dict) else {}


# --- migrate config: read a repo's existing Codex config ----------------------------
# Neutral items for install/loome_install/migrate.py; values pass through as read.

_RULE_PATTERN = re.compile(r'\bpattern\s*=\s*\[(.*?)\]\s*[,)]')
_RULE_DECISION_ARG = re.compile(r'\bdecision\s*=\s*"(\w+)"')
_RULE_DECISION = {"allow": "allow", "prompt": "ask", "forbidden": "deny", None: "allow"}
_SERVER_KEYS = ("command", "args", "env", "url", "cwd")


def _read_servers(data: dict, source: str, ctx: dict | None = None) -> dict:
    """Neutral server declarations from a parsed config.toml (loome's own tables skipped)."""
    servers = data.get("mcp_servers") or {}
    if not isinstance(servers, dict):
        raise ValueError(f"{source}: 'mcp_servers' must be a table")
    out = {}
    for name, s in sorted(servers.items()):
        if not isinstance(s, dict) or (ctx is not None and owns_mcp(s, ctx)):
            continue
        decl = {k: s[k] for k in _SERVER_KEYS if k in s}
        for key in ("http_headers", "env_http_headers"):
            if not isinstance(s.get(key) or {}, dict):
                raise ValueError(f"{source}: mcp_servers.{name}.{key} must be a table")
        headers = dict(s.get("http_headers") or {})
        for header, var in (s.get("env_http_headers") or {}).items():
            headers[header] = {"secret": var}
        if headers:
            decl["headers"] = headers
        if s.get("bearer_token_env_var"):
            decl["bearer_secret"] = s["bearer_token_env_var"]
        used = set(_SERVER_KEYS) | {"http_headers", "env_http_headers", "bearer_token_env_var"}
        decl["dropped_keys"] = sorted(set(s) - used)
        decl["source"] = source
        out[name] = decl
    return out


def _read_rules(rules_dir: Path, label: str, layer: str) -> list[dict]:
    """Neutral rules from *.rules files (loome's own generated file skipped)."""
    out = []
    for path in sorted(rules_dir.glob("*.rules")) if rules_dir.is_dir() else []:
        rel = f"{label}/rules/{path.name}"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            raise ValueError(f"{rel}: not UTF-8 text") from None
        if lines and lines[0].endswith("Generated by loome install; do not edit. Changes are overwritten."):
            continue  # loome's own output
        for line in lines:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            pat = _RULE_PATTERN.search(line)
            dec = _RULE_DECISION_ARG.search(line)
            decision = dec.group(1) if dec else None
            words = None
            if pat and line.strip().startswith("prefix_rule("):
                try:
                    words = json.loads(f"[{pat.group(1)}]")
                except ValueError:
                    words = None
            # A decision we could not read is never taken as the default (allow).
            if not (isinstance(words, list) and words and all(isinstance(w, str) for w in words)
                    and decision in _RULE_DECISION and (dec or "decision" not in line)):
                out.append({"kind": "other", "source": rel, "layer": layer,
                            "decision": "allow", "text": line.strip()})
                continue
            out.append({"kind": "command", "words": words, "prefix": True, "source": rel,
                        "layer": layer, "decision": _RULE_DECISION[decision],
                        "text": line.strip()})
    return out


def migrate_read(repo: str) -> dict:
    base = Path(repo) / ".codex"
    out = {"rules": [], "servers": {}, "hooks": [], "notes": []}
    cfg = base / "config.toml"
    if cfg.is_file():
        try:
            data = tomllib.loads(cfg.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise ValueError(f".codex/config.toml: invalid TOML ({exc})") from None
        out["servers"] = _read_servers(data, ".codex/config.toml")
        for key in sorted(set(data) - {"mcp_servers"}):
            out["notes"].append({"source": ".codex/config.toml", "item": key, "layer": "machine",
                                 "why": "approval, sandbox, model and trust settings belong to the "
                                        "environment profile or the machine"})
    out["rules"] = _read_rules(base / "rules", ".codex", "project")
    hooks = base / "hooks.json"
    if hooks.is_file():
        try:
            data = json.loads(hooks.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(f".codex/hooks.json: invalid JSON ({exc})") from None
        for event, groups in sorted((data.get("hooks") or {}).items()):
            for group in groups if isinstance(groups, list) else []:
                for hook in (group or {}).get("hooks") or []:
                    if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                        out["hooks"].append({"source": ".codex/hooks.json", "event": event,
                                             "command": hook["command"]})
    return out


# --- migrate user: read the user's own Codex config ---------------------------------
# approval_policy never is the bypass mode; the sandbox and its network switch map to
# the posture keys (see core/environments/README.md).

# untrusted, on-failure and read-only are stricter than any posture value renders back,
# so they are reported (dropped), never stored as something looser.
_APPROVAL = {"never": "bypass", "on-request": "ask"}
_SANDBOX = {"danger-full-access": False, "workspace-write": True}


def migrate_read_user(ctx: dict) -> dict:
    home = _codex_home()
    label = "$CODEX_HOME" if os.environ.get("CODEX_HOME") else "~/.codex"
    src = f"{label}/config.toml"
    out = {"rules": [], "servers": {}, "hooks": [], "notes": [], "posture": {}, "posture_rank": 1}
    cfg = home / "config.toml"
    if cfg.is_file():
        try:
            data = tomllib.loads(cfg.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise ValueError(f"{src}: invalid TOML ({exc})") from None
        out["servers"] = _read_servers(data, src, ctx)
        posture = out["posture"]
        owned = ctx.get("loome_values") or {}

        def loome_wrote(path: list, value) -> bool:
            key = json.dumps([str(cfg.resolve()), path])
            return key in owned and owned[key] == value

        for key, table, field in (("approval_policy", _APPROVAL, "permission_mode"),
                                  ("sandbox_mode", _SANDBOX, "sandbox")):
            if key in data and loome_wrote([key], data[key]):
                continue  # the environment's posture as loome rendered it, not the user's
            if key in data:
                if isinstance(data[key], str) and data[key] in table:
                    posture[field] = table[data[key]]
                else:
                    out["notes"].append({"source": src, "item": f"{key} = {data[key]!r}",
                                         "layer": "dropped",
                                         "why": "no loome posture for this value (storing the "
                                                "nearest one would loosen it)"})
        wsw = data.get("sandbox_workspace_write") or {}
        if not isinstance(wsw, dict):
            raise ValueError(f"{src}: 'sandbox_workspace_write' must be a table")
        if isinstance(wsw.get("network_access"), bool) and "sandbox_mode" in data \
                and posture.get("sandbox") is None:
            # The sandbox value was dropped (read-only): its network switch had no effect there,
            # and stored alone it would open the network under workspace-write.
            out["notes"].append({"source": src, "item": "sandbox_workspace_write.network_access",
                                 "layer": "dropped", "why": "belongs to a sandbox mode loome "
                                                           "does not store"})
        elif isinstance(wsw.get("network_access"), bool) and \
                not loome_wrote(["sandbox_workspace_write", "network_access"], wsw["network_access"]):
            posture["network"] = wsw["network_access"]
        rest = set(wsw) - {"network_access"}
        if loome_wrote(["sandbox_workspace_write", "writable_roots"], wsw.get("writable_roots")):
            rest.discard("writable_roots")  # loome's store directory (the local environment)
        for key in sorted(rest):
            out["notes"].append({"source": src, "item": f"sandbox_workspace_write.{key}",
                                 "layer": "machine", "why": "no loome form; stays on this machine"})
        for key in sorted(set(data) - {"mcp_servers", "approval_policy", "sandbox_mode",
                                       "sandbox_workspace_write"}):
            if isinstance(data[key], dict) and data[key] and all(
                    loome_wrote([key, k], v) for k, v in data[key].items()):
                continue
            out["notes"].append({"source": src, "item": key, "layer": "machine",
                                 "why": "model, trust and other host settings stay on this machine"})
    out["rules"] = _read_rules(home / "rules", label, "user")
    return out
