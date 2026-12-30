#!/usr/bin/env python3
"""Research prototype: inventory agent config by owner, snapshot it into layers, restore it.

Not part of loome's install path. Standard library only. Reads the real machine read-only;
writes only under --out / --home / --repo given on the command line. Secret values are never
written: the snapshot keeps names, and restore reads values from a 0600 dotenv at runtime.

  layers.py inventory --home ~ --repo ~/code/workspace            > inventory.json
  layers.py snapshot  --home ~ --repo ~/code/workspace --out snap
  layers.py restore   --snap snap --home <fake> --repo <clone> --env local [--secrets <file>]
  layers.py measure   --home ~ --repo ~/code/workspace --home2 <fake> --repo2 <clone>
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

SECRET_KEY = re.compile(r"(TOKEN|PASSWORD|PASSWD|SECRET|API_?KEY|_KEY$|^KEY$|PRIVATE_KEY|CREDENTIAL|COOKIE"
                        r"|^AUTH$|_AUTH$|AUTHORIZATION|SESSION_?ID$)", re.I)
SECRET_FLAG_NAME = r"[a-z0-9-]*(?:api-?key|token|password|passwd|secret|credential)"
SECRET_FLAG = re.compile(rf"^--((?!no-){SECRET_FLAG_NAME}|[a-z0-9-]*-key)=(.+)$", re.I)
# A bare flag takes the next argument as its value only for clearly secret names (never --no-*).
SECRET_FLAG_BARE = re.compile(rf"^--((?!no-){SECRET_FLAG_NAME})$", re.I)
NOT_A_SECRET = re.compile(r"^(true|false|null|yes|no|on|off|\d+)$", re.I)
SECRET_QUERY = re.compile(r"([?&](?:[a-z_]*(?:key|token|secret|password|auth)[a-z_]*)=)([^&#]+)", re.I)
# Shapes of common tokens, scanned in every snapshot file whether or not the value was recognised.
TOKEN_SHAPES = re.compile(r"(glpat-[\w-]{10,}|figd_[\w-]{10,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|"
                          r"sk-[A-Za-z0-9_-]{20,}|xox[abposr]-[\w-]{10,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)")
# An external suite's installer owns these user-level skills (from E-env-export-compare.md).
EXT_SUITE_SKILLS = {"ext-suite", "ext-feedback", "advance-bug", "capture-feedback", "complete-requirement",
                  "find-product-work", "investigate-incident", "organize-feedback", "report-bug",
                  "review-design", "revise-requirement", "start-requirement"}
# Project skills per skill-types.md; the rest of the repo's skills are loome-kind candidates.
PROJECT_SKILLS = {"drafting-weekly-report", "exporting-parent-bound-students", "summarizing-requirement-mrs"}
PERSON_SKILLS = {"phone-harness"}
# Claude user-settings keys: person preference / environment posture / host state.
CLAUDE_PERSON_KEYS = {"modelSettings", "theme", "includeCoAuthoredBy", "enabledPlugins", "extraKnownMarketplaces"}
CLAUDE_POSTURE_KEYS = {"skipDangerousModePermissionPrompt"}
CODEX_PERSON_KEYS = {"model", "model_reasoning_effort", "service_tier", "features", "memories"}
CODEX_POSTURE_KEYS = {"sandbox_mode", "sandbox_workspace_write"}
CODEX_HOST_KEYS = {"notify", "desktop", "tui", "marketplaces", "plugins"}
HOST_MCP = {"node_repl", "computer-use"}
# Tool names in permission rules that belong to host/account connectors, not to the project.
HOST_TOOL_PREFIXES = ("mcp__claude-in-chrome", "mcp__computer-use", "mcp__Claude_Browser",
                      "mcp__ccd_", "mcp__1a59c906")


def jload(p: Path):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def tload(p: Path):
    try:
        return tomllib.loads(p.read_text())
    except (OSError, ValueError):
        return None


def ignored(repo: Path, rel: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", rel]).returncode == 0


def machine_paths(s: str, home: Path) -> list[str]:
    found = []
    if re.search(r"/\.nvm/versions/node/v[\d.]+", s):
        found.append("nvm-versioned-node")
    if "/.local/share/uv/python/" in s:
        found.append("uv-versioned-python")
    if "/.ext-suite/" in s:
        found.append("ext-suite-install-path")
    if re.search(r"/Users/(?!%s/)[^/]+/" % re.escape(home.name), s):
        found.append("other-user-home")
    elif str(home) in s or "/private/tmp/" in s:
        found.append("this-machine-path")
    return found


class Secrets:
    """Collects secret names (and, in memory only, the values for the leak check)."""

    def __init__(self):
        self.names: dict[str, list[str]] = {}
        self.values: set[str] = set()

    def note(self, name: str, value: str, where: str) -> str:
        # Only values that could plausibly be secrets join the leak scan; short values, booleans and
        # numbers would match unrelated text everywhere and abort every snapshot.
        if value and not value.startswith("${") and len(value) >= 8 and not NOT_A_SECRET.match(value):
            self.values.add(value)
        self.names.setdefault(name, [])
        if where not in self.names[name]:
            self.names[name].append(where)
        return "${%s}" % name


def neutral_server(name: str, spec: dict, sec: Secrets, where: str) -> dict:
    """Host-neutral connector: secrets become {"secret": NAME}, versioned runtimes become plain tools."""
    out: dict = {}
    base = name.upper().replace("-", "_")

    def scrub_url(url: str) -> str:
        def rep(m):
            var = f"{base}_URL_{m.group(1).strip('?&=').upper()}"
            return m.group(1) + sec.note(var, m.group(2), where)
        return SECRET_QUERY.sub(rep, url)

    if "url" in spec:
        out["url"] = scrub_url(spec["url"])
        for h, v in (spec.get("headers") or {}).items():
            m = re.match(r"Bearer (.+)", v)
            if m:
                out["bearer_secret"] = base + "_TOKEN"
                sec.note(out["bearer_secret"], m.group(1), where)
            else:
                # Header values are treated as secret by default (Authorization, PRIVATE-TOKEN, X-API-Key…).
                var = f"{base}_{h.upper().replace('-', '_')}"
                sec.note(var, str(v), where)
                out.setdefault("secret_headers", {})[h] = var
        return out
    cmd = spec.get("command", "")
    out["command"] = Path(cmd).name if ("/.nvm/" in cmd or "/.local/share/uv" in cmd) else cmd
    args, env = [], {}
    it = iter(spec.get("args") or [])
    for a in it:
        a = str(a)
        if a == "--python":  # uvx --python <versioned path>: let the tool manager pick
            next(it, None)
            continue
        m = SECRET_FLAG.match(a)
        bare = SECRET_FLAG_BARE.match(a)
        if m or bare:
            var = (m or bare).group(1).upper().replace("-", "_")
            if bare:
                nxt = next(it, None)
                if nxt is None or str(nxt).startswith("-"):
                    # A flag without a value: keep both as plain args.
                    args.append(a)
                    if nxt is not None:
                        args.append(str(nxt))
                    continue
                value = str(nxt)
            else:
                value = m.group(2)
            sec.note(var, value, where)
            # Most CLIs also read the same value from the environment; pass it there, not in argv.
            env[var] = {"secret": var}
            continue
        if "://" in a:
            a = scrub_url(a)
        args.append(a)
    for k, v in (spec.get("env") or {}).items():
        if k == "PATH":
            continue  # a pinned PATH is a machine fact; tool managers provide it
        if SECRET_KEY.search(k):
            sec.note(k, str(v), where)
            env[k] = {"secret": k}
        elif TOKEN_SHAPES.search(str(v)):
            sec.note(k, str(v), where)
            env[k] = {"secret": k}
        else:
            env[k] = {"value": scrub_url(v) if isinstance(v, str) and "://" in v else v}
    out["args"] = args
    if env:
        out["env"] = env
    return out


# ---------------------------------------------------------------- inventory

def inventory(home: Path, repo: Path) -> list[dict]:
    items: list[dict] = []

    def add(item, location, current, expected, conflict="", action="", kind="setting"):
        items.append({"item": item, "kind": kind, "location": location, "current": current,
                      "expected": expected, "conflict": conflict, "action": action})

    us = jload(home / ".claude/settings.json") or {}
    for k, v in us.items():
        loc = "~/.claude/settings.json"
        if k == "permissions":
            for pk, pv in v.items():
                if pk == "defaultMode":
                    add(f"permissions.defaultMode={pv}", loc, "person", "environment",
                        "安全姿态随用户文件走，会被带到云端和同事机器" if pv == "bypassPermissions" else "",
                        "移到环境配置档（本机可放宽，云端/bot 不继承）")
                else:
                    add(f"permissions.{pk} ({len(pv)} 条)", loc, "person", "person", "", "进个人层")
        elif k == "hooks":
            for ev, lst in v.items():
                for m in lst:
                    for h in m.get("hooks", []):
                        mp = machine_paths(h.get("command", ""), home)
                        add(f"hook {ev}", loc, "person", "external:ext-suite" if "ext-suite-install-path" in mp else "person",
                            "写死 " + ",".join(mp) if mp else "", "登记为 ext-suite 的副作用，不搬；doctor 检查")
        elif k in CLAUDE_PERSON_KEYS:
            add(k, loc, "person", "person", "", "进个人层")
        elif k in CLAUDE_POSTURE_KEYS:
            add(k, loc, "person", "environment", "关掉危险模式提示，随用户文件走", "移到环境配置档")
        else:
            add(k, loc, "person", "machine(host state)", "宿主运行状态混在设置里", "不搬", kind="state")

    cj = jload(home / ".claude.json") or {}
    for n, s in (cj.get("mcpServers") or {}).items():
        add(f"mcp {n}", "~/.claude.json", "person", "person",
            "与宿主状态（oauthAccount、projects 等）同一文件", "进个人层 connectors，生成到各宿主")
    add(f"~/.claude.json 其他键 ({len([k for k in cj if k != 'mcpServers'])} 个)", "~/.claude.json", "host", "machine(host state)", "", "不搬", kind="state")

    sk = home / ".claude/skills"
    for e in sorted(sk.iterdir()) if sk.is_dir() else []:
        if e.name in (".trash",):
            add(e.name, "~/.claude/skills", "host", "machine", "", "不搬", kind="skill")
        elif e.name == "synced":
            add("synced/ (账号同步)", "~/.claude/skills", "host", "host-provided", "", "不搬；登录同一账号即得", kind="skill")
        elif e.name in EXT_SUITE_SKILLS:
            add(e.name, "~/.claude/skills", "external:ext-suite", "external:ext-suite", "", "登记安装器与检查命令", kind="skill")
        else:
            add(e.name, "~/.claude/skills", "person", "person", "", "移到 ~/.loome/user/skills", kind="skill")
    ck = home / ".codex/skills"
    for e in sorted(ck.iterdir()) if ck.is_dir() else []:
        if e.name.startswith("."):
            add(e.name, "~/.codex/skills", "host", "host-provided", "", "不碰", kind="skill")
        elif e.name in PERSON_SKILLS:
            add(e.name, "~/.codex/skills", "person", "person", "只给 Codex 可见；迁走后 Claude 也可见", "迁到 ~/.loome/user/skills（决定可见宿主）", kind="skill")
        else:
            add(e.name, "~/.codex/skills", "person", "project(旧副本)", "与仓库 skill 同名的旧副本", "退役（trash）", kind="skill")

    ct = tload(home / ".codex/config.toml") or {}
    for k, v in ct.items():
        loc = "~/.codex/config.toml"
        if k == "mcp_servers":
            for n, s in v.items():
                blob = json.dumps(s)
                if n in HOST_MCP:
                    add(f"mcp {n}", loc, "host", "host-provided", "", "不搬")
                else:
                    secrets = [ek for ek in (s.get("env") or {}) if SECRET_KEY.search(ek)]
                    c = ["与项目 .mcp.json 重复的定义"]
                    if secrets:
                        c.append(f"明文密钥 {len(secrets)} 个")
                    c += machine_paths(blob, home)
                    add(f"mcp {n}", loc, "person", "project", "；".join(c), "删除；由项目 connectors 生成项目级 .codex/config.toml")
        elif k == "projects":
            add(f"projects 信任 ({len(v)} 条)", loc, "person", "machine", "绝对路径", "restore 按 clone 位置重算")
        elif k in CODEX_PERSON_KEYS:
            add(k, loc, "person", "person", "", "进个人层")
        elif k in CODEX_POSTURE_KEYS:
            add(k, loc, "person", "environment", "", "移到环境配置档")
        elif k in CODEX_HOST_KEYS:
            add(k, loc, "host", "host-provided", "Codex 应用写入，含本机路径" if "/Users/" in json.dumps(v) else "", "不搬")
        else:
            add(k, loc, "person", "person?", "", "待归类")

    # Repo layer.
    rs = jload(repo / ".claude/settings.json") or {}
    ig = ignored(repo, ".claude/settings.json")
    perm = rs.get("permissions", {}).get("allow", [])
    host_rules = [r for r in perm if r.startswith(HOST_TOOL_PREFIXES)]
    person_rules = [r for r in perm if r.startswith("mcp__mini-")]
    add(f"permissions.allow 项目规则 ({len(perm) - len(host_rules) - len(person_rules)} 条)", ".claude/settings.json",
        "project(未入库)" if ig else "project", "project", "被 .gitignore 的 .claude/* 忽略" if ig else "", "取消忽略并入库")
    add(f"permissions.allow 宿主连接器规则 ({len(host_rules)} 条)", ".claude/settings.json", "project", "adapter:claude-code",
        "宿主/账号专属工具名（浏览器、computer-use、文档连接器 id）写在项目层", "移到 Claude Code 适配器的环境默认")
    add(f"permissions.allow 个人连接器规则 ({len(person_rules)} 条)", ".claude/settings.json", "project", "person",
        "个人设备（macmini）连接器的权限写在项目层", "随个人 connectors 生成")
    for ev, lst in (rs.get("hooks") or {}).items():
        for m in lst:
            for h in m.get("hooks", []):
                add(f"hook {ev} {Path(h['command'].split()[-1] if 'conf' not in h['command'] else h['command'].split()[1]).name}",
                    ".claude/settings.json", "project(未入库)" if ig else "project", "project",
                    "被忽略" if ig else "", "入库；Codex 用 hooks.json 等价生成")
    ls = jload(repo / ".claude/settings.local.json") or {}
    for k, v in ls.items():
        if k == "permissions":
            mp = [r for r in v.get("allow", []) if machine_paths(r, home)]
            add(f"local permissions.allow ({len(v.get('allow', []))} 条，{len(mp)} 条含本机路径)", ".claude/settings.local.json",
                "machine", "machine", "", "不入库；restore 按目标机路径重算")
        else:
            add(k, ".claude/settings.local.json", "machine", "person", "", "由个人层选择的 connectors 生成")
    mj = jload(repo / ".mcp.json") or {}
    for n, s in (mj.get("mcpServers") or {}).items():
        blob = json.dumps(s)
        c = ["被忽略"] if ignored(repo, ".mcp.json") else []
        nsec = sum(1 for k in (s.get("env") or {}) if SECRET_KEY.search(k)) + sum(1 for a in s.get("args", []) if SECRET_FLAG.match(str(a)))
        if nsec:
            c.append(f"明文密钥 {nsec} 个")
        c += machine_paths(blob, home)
        add(f"mcp {n}", ".mcp.json", "project+secret", "project（定义）+ person（密钥值）", "；".join(c),
            "定义进 .loome/config/connectors.json，值进个人密钥库，生成 ${NAME}")
    cp = tload(repo / ".codex/config.toml") or {}
    for n, s in (cp.get("mcp_servers") or {}).items():
        c = ["被忽略"] if ignored(repo, ".codex/config.toml") else []
        c += machine_paths(json.dumps(s), home)
        add(f"codex mcp {n}", ".codex/config.toml", "project+secret", "project（生成物）", "；".join(c), "由 connectors 生成，env_vars 转发")
    for rel in (".agents/skills", ".claude/skills"):
        d = repo / rel
        names = sorted(e.name for e in d.iterdir()) if d.is_dir() else []
        add(f"{rel} ({len(names)} 个)", rel, "project", "project + loome（按 skill-types）",
            f"{len([n for n in names if n not in PROJECT_SKILLS])} 个通用流程 skill 应归 loome", "迁移时分拣", kind="skill")
    hp = subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath"], capture_output=True, text=True).stdout.strip()
    if hp:
        add(f"git core.hooksPath={hp}", ".git/config", "machine", "project(git 适配器)", "每个 clone 要重新设置", "restore 设置")
    bot = home / "code/bot/policy"
    if bot.is_dir():
        add("bot routing.json（成员、模式、群、项目）", "~/code/bot/policy", "environment:bot", "environment:bot", "", "留在 bot 环境；只把 schema 进 loome")
        add("bot machine.json（DWS 标识、工具路径）", "~/code/bot/policy", "machine", "machine", "", "不搬")
        add("bot MCP 网关的服务定义", "读 workspace .mcp.json", "project+secret", "environment:bot（选择）+ project（定义）",
            ".mcp.json 改成 ${NAME} 后网关拿到字面量", "网关改读 connectors + 个人密钥库")
    return items


# ---------------------------------------------------------------- snapshot

def snapshot(home: Path, repo: Path, out: Path) -> dict:
    if out.exists():
        sys.exit(f"refusing to overwrite {out}")
    sec = Secrets()
    proj_conn, person_conn = {}, {}
    for n, s in ((jload(repo / ".mcp.json") or {}).get("mcpServers") or {}).items():
        proj_conn[n] = neutral_server(n, s, sec, ".mcp.json")
    for n, s in ((jload(home / ".claude.json") or {}).get("mcpServers") or {}).items():
        person_conn[n] = neutral_server(n, s, sec, "~/.claude.json")
    # Codex copies of the same servers: only harvest secret names, the definition is the project's.
    for src, t in (("~/.codex/config.toml", tload(home / ".codex/config.toml")), (".codex/config.toml", tload(repo / ".codex/config.toml"))):
        for n, s in ((t or {}).get("mcp_servers") or {}).items():
            if n not in HOST_MCP:
                neutral_server(n, s, sec, src)
    rs = jload(repo / ".claude/settings.json") or {}
    allow = rs.get("permissions", {}).get("allow", [])
    us = jload(home / ".claude/settings.json") or {}
    ct = tload(home / ".codex/config.toml") or {}

    layers = {
        "project/.loome/config/connectors.json": {"servers": proj_conn},
        "project/.loome/config/claude-code.json": {
            "permissions": {"allow": [r for r in allow if not r.startswith(HOST_TOOL_PREFIXES) and not r.startswith("mcp__mini-")]},
            "hooks": rs.get("hooks", {})},
        "project/.loome/config/externals.json": {"externals": {}},
        "person/person.json": {
            "claude-code": {k: us[k] for k in sorted(CLAUDE_PERSON_KEYS) if k in us} | {
                "permissions": {k: v for k, v in us.get("permissions", {}).items() if k != "defaultMode"}},
            "codex": {k: ct[k] for k in sorted(CODEX_PERSON_KEYS) if k in ct},
            "enabled_connectors": sorted(proj_conn) + sorted(person_conn),
            "skill_hosts": {"phone-harness": ["codex"]},
        },
        "person/connectors.json": {"servers": person_conn,
                                    "permissions": [r for r in allow if r.startswith("mcp__mini-")]},
        "person/externals.json": {"externals": {"ext-suite": {
            "install": "see ext-suite skill (installer-owned)",
            "check": ["test -x ~/.ext-suite/bin/entry.mjs"] + [f"test -d ~/.claude/skills/{s}" for s in sorted(EXT_SUITE_SKILLS)],
            "owns": {"skills": sorted(EXT_SUITE_SKILLS), "hooks": ["SessionStart", "UserPromptSubmit"]},
            "runtime": {"node": ">=24"}}}},
        "person/secrets.names.json": {"secrets": {k: {"used_in": v, "source": "dotenv:~/.loome/secrets.env"} for k, v in sorted(sec.names.items())}},
        "environments/local.json": {"claude-code": {"permissions": {"defaultMode": us.get("permissions", {}).get("defaultMode", "default")},
                                                     **{k: us[k] for k in CLAUDE_POSTURE_KEYS if k in us},
                                                     "permissions_extra": [r for r in allow if r.startswith(HOST_TOOL_PREFIXES)]},
                                     "codex": {k: ct[k] for k in sorted(CODEX_POSTURE_KEYS) if k in ct},
                                     "connectors": "all-enabled"},
        "environments/cloud.json": {"claude-code": {"permissions": {"defaultMode": "acceptEdits"}},
                                     "codex": {"sandbox_mode": "workspace-write"},
                                     "connectors": ["gitlab"], "secrets_from": "platform",
                                     "network_allow": ["<gitlab host>", "registry.npmjs.org", "pypi.org"]},
        "environments/bot.json": {"claude-code": {"flags": ["--restricted", "--strict-mcp-config", "--setting-sources", ""]},
                                   "connectors": {"gitlab": "read-only tools", "mcp-server-tapd": "read-only tools", "figma": "get_figma_data"},
                                   "secrets_from": "router process (owner's store), never in sandbox",
                                   "skills": "allow-list in bot policy, built into read-only plugin",
                                   "members_and_modes": "bot policy/routing.json (environment-owned, not in loome snapshot)"},
    }
    for rel, data in layers.items():
        p = out / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    # User skills (person layer): copy regular files only; refuse links (they could point at ~/.ssh).
    for name in sorted(PERSON_SKILLS):
        for base in (home / ".codex/skills", home / ".claude/skills", home / ".loome/user/skills"):
            src = base / name
            if (src / "SKILL.md").is_file():
                links = [str(p.relative_to(src)) for p in src.rglob("*") if p.is_symlink()]
                if src.is_symlink() or links:
                    shutil.rmtree(out)
                    sys.exit(f"skill {name} contains symlinks {links or [str(src)]}; snapshot removed")
                shutil.copytree(src, out / "person/skills" / name, symlinks=True)
                break
    # Leak check: values recognised as secrets, plus known token shapes anywhere (catches values the
    # recogniser missed, e.g. inside copied permission rules or hooks). It is not a general scan.
    leaks = []
    for p in out.rglob("*"):
        if p.is_file():
            text = p.read_text(errors="ignore")
            if any(v in text for v in sec.values) or TOKEN_SHAPES.search(text):
                leaks.append(str(p.relative_to(out)))
    if leaks:
        shutil.rmtree(out)
        sys.exit(f"secret value or token shape found in {leaks}; snapshot removed")
    index = {"layers": sorted(layers), "secrets": sorted(sec.names),
             "leak_check": "passed (recognised values and known token shapes)"}
    (out / "snapshot.json").write_text(json.dumps(index, indent=2) + "\n")
    return index


# ---------------------------------------------------------------- restore

def to_claude(server: dict) -> dict:
    if "url" in server:
        d = {"type": "http", "url": server["url"]}
        headers = {h: "${%s}" % var for h, var in server.get("secret_headers", {}).items()}
        if server.get("bearer_secret"):
            headers["Authorization"] = "Bearer ${%s}" % server["bearer_secret"]
        if headers:
            d["headers"] = headers
        return d
    d = {"command": server["command"], "args": server.get("args", [])}
    env = {k: ("${%s}" % v["secret"] if "secret" in v else v["value"]) for k, v in server.get("env", {}).items()}
    if env:
        d["env"] = env
    return d


def toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{json.dumps(k)} = {toml_value(x)}" for k, x in v.items()) + " }"
    return json.dumps(str(v))


def to_codex(name: str, server: dict) -> list[str]:
    lines = [f"[mcp_servers.{json.dumps(name)}]"]
    if "url" in server:
        lines.append(f"url = {toml_value(server['url'])}")
        if server.get("bearer_secret"):
            lines.append(f"bearer_token_env_var = {toml_value(server['bearer_secret'])}")
        if server.get("secret_headers"):
            lines.append(f"env_http_headers = {toml_value(server['secret_headers'])}")
        # A ${NAME} left in the URL (a query-string secret) is not expanded by Codex (实测);
        # restore reports it through the needed-secrets check, the server will fail on Codex.
        return lines
    lines += [f"command = {toml_value(server['command'])}", f"args = {toml_value(server.get('args', []))}"]
    plain = {k: v["value"] for k, v in server.get("env", {}).items() if "value" in v}
    fwd = [v["secret"] for v in server.get("env", {}).values() if "secret" in v]
    if plain:
        lines.append(f"env = {toml_value(plain)}")
    if fwd:
        # Codex does not expand ${NAME} and does not pass the parent env to MCP servers (实测),
        # so secrets are forwarded by name. The env var name must equal the server's own name.
        lines.append(f"env_vars = {toml_value(fwd)}")
    return lines


def write(p: Path, text: str, mode: int | None = None):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    if mode:
        p.chmod(mode)


def restore(snap: Path, home: Path, repo: Path, env_name: str, secrets: Path | None) -> dict:
    home, repo = home.resolve(), repo.resolve()
    L = lambda rel: jload(snap / rel) or {}
    conn = L("project/.loome/config/connectors.json")["servers"]
    pconn = L("person/connectors.json")
    person = L("person/person.json")
    if not (snap / f"environments/{env_name}.json").is_file():
        sys.exit(f"unknown environment profile {env_name!r}")
    envp = L(f"environments/{env_name}.json")
    proj_claude = L("project/.loome/config/claude-code.json")
    report = {"written": [], "checks": []}

    # Project layer -> repo (in a real setup these files are committed; here we overlay a clone).
    for rel in ("connectors.json", "claude-code.json", "externals.json"):
        write(repo / ".loome/config" / rel, (snap / "project/.loome/config" / rel).read_text())
    enabled = set(person.get("enabled_connectors", []))
    if isinstance(envp.get("connectors"), list):
        enabled &= set(envp["connectors"])
    proj_enabled = {n: s for n, s in conn.items() if n in enabled}
    write(repo / ".mcp.json", json.dumps({"mcpServers": {n: to_claude(s) for n, s in proj_enabled.items()}}, indent=2) + "\n")
    perms = list(proj_claude["permissions"]["allow"])
    write(repo / ".claude/settings.json", json.dumps({"permissions": {"allow": perms}, "hooks": proj_claude["hooks"]}, indent=2) + "\n")
    local = {"enabledMcpjsonServers": sorted(proj_enabled),
             "permissions": {"allow": envp.get("claude-code", {}).get("permissions_extra", []) + pconn.get("permissions", [])}}
    write(repo / ".claude/settings.local.json", json.dumps(local, indent=2) + "\n")
    write(repo / ".codex/config.toml", "\n\n".join("\n".join(to_codex(n, s)) for n, s in proj_enabled.items()) + "\n")
    report["written"] += [".mcp.json", ".claude/settings.json", ".claude/settings.local.json", ".codex/config.toml"]

    # Person + environment layers -> fake HOME.
    cc = dict(person.get("claude-code", {}))
    cc_perm = dict(cc.pop("permissions", {}))
    env_cc = envp.get("claude-code", {})
    if "permissions" in env_cc:
        cc_perm.update(env_cc["permissions"])
    cc.update({k: v for k, v in env_cc.items() if k not in ("permissions", "permissions_extra", "flags")})
    cc["permissions"] = cc_perm
    write(home / ".claude/settings.json", json.dumps(cc, indent=2, sort_keys=True) + "\n")
    # Person connectors follow the same environment selection as project ones.
    person_enabled = {n: s for n, s in pconn.get("servers", {}).items() if n in enabled}
    write(home / ".claude.json", json.dumps({"mcpServers": {n: to_claude(s) for n, s in person_enabled.items()}}, indent=2) + "\n")
    codex = dict(person.get("codex", {})) | envp.get("codex", {})
    top = [f"{k} = {toml_value(v)}" for k, v in codex.items() if not isinstance(v, dict)]
    tables = [f"[{k}]\n" + "\n".join(f"{kk} = {toml_value(vv)}" for kk, vv in v.items()) for k, v in codex.items() if isinstance(v, dict)]
    pc = ["\n".join(to_codex(n, s)) for n, s in person_enabled.items()]
    trust = f'[projects.{json.dumps(str(repo.resolve()))}]\ntrust_level = "trusted"'  # machine layer, recomputed
    write(home / ".codex/config.toml", "\n".join(top) + "\n\n" + "\n\n".join(tables + pc + [trust]) + "\n")
    report["written"] += ["~/.claude/settings.json", "~/.claude.json", "~/.codex/config.toml"]

    # User skills: one copy under ~/.loome/user/skills, pointers per allowed host.
    hosts_dir = {"claude-code": ".claude/skills", "codex": ".agents/skills"}
    for sd in sorted((snap / "person/skills").glob("*")):
        dest = home / ".loome/user/skills" / sd.name
        shutil.copytree(sd, dest, dirs_exist_ok=True)
        for host in person.get("skill_hosts", {}).get(sd.name, list(hosts_dir)):
            link = home / hosts_dir[host] / sd.name
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.is_symlink() or link.exists():
                if not (link.is_symlink() and link.resolve() == dest.resolve()):
                    report["checks"].append({"skill_link": str(link), "ok": False, "reason": "path taken"})
                continue
            link.symlink_to(dest)
        report["written"].append(f"~/.loome/user/skills/{sd.name}")

    # Externals and secrets are checked, not reproduced.
    for name, x in {**L("person/externals.json")["externals"], **L("project/.loome/config/externals.json")["externals"]}.items():
        # Check commands come from the person's own env repo or the project (both trusted inputs);
        # only a leading "~/" is expanded, and their output is kept off restore's JSON.
        miss = [c for c in x["check"]
                if subprocess.run(re.sub(r"(^|\s)~/", lambda m: m.group(1) + str(home) + "/", c), shell=True,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0]
        report["checks"].append({"external": name, "ok": not miss, "missing": len(miss)})
    have = {}
    if secrets and secrets.is_file():
        if secrets.stat().st_mode & 0o077:
            report["checks"].append({"secrets_file": "mode too open", "ok": False})
        for line in secrets.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key = line.split("=", 1)[0].strip()
                have[key.removeprefix("export ").strip()] = True
    # Only the secrets of connectors enabled in this environment (project and person) are required.
    needed = set()
    for s in list(proj_enabled.values()) + list(person_enabled.values()):
        needed |= {v["secret"] for v in s.get("env", {}).values() if "secret" in v}
        needed |= set(s.get("secret_headers", {}).values())
        # ${NAME} references left in the URL, args or plain env values (query-string secrets).
        refs = " ".join([s.get("url", ""), *map(str, s.get("args", [])),
                         *(str(v.get("value", "")) for v in s.get("env", {}).values())])
        needed |= set(re.findall(r"\$\{(\w+)\}", refs))
        if s.get("bearer_secret"):
            needed.add(s["bearer_secret"])
    for n in sorted(needed):
        report["checks"].append({"secret": n, "ok": n in have})
    return report


# ---------------------------------------------------------------- measure

def meaning(home: Path, repo: Path) -> dict:
    """What the agent can do, independent of how it is spelled: rule sets, hooks, servers, skills."""
    m: dict = {}
    for scope, p in (("user", home / ".claude/settings.json"), ("repo", repo / ".claude/settings.json"), ("local", repo / ".claude/settings.local.json")):
        d = jload(p) or {}
        for r in d.get("permissions", {}).get("allow", []):
            m[f"perm:{r}"] = scope
        for r in d.get("permissions", {}).get("ask", []):
            m[f"ask:{r}"] = scope
        if "defaultMode" in d.get("permissions", {}):
            m["defaultMode"] = d["permissions"]["defaultMode"]
        for ev, lst in (d.get("hooks") or {}).items():
            for mm in lst:
                for h in mm.get("hooks", []):
                    m[f"hook:{ev}:{h['command']}"] = scope
        for k in CLAUDE_PERSON_KEYS | CLAUDE_POSTURE_KEYS:
            if k in d and scope == "user":
                m[f"user:{k}"] = json.dumps(d[k], sort_keys=True)
    def srv(prefix, servers):
        for n, s in servers.items():
            if "url" in s:
                m[f"{prefix}:{n}"] = f"url {s['url']} auth={'yes' if s.get('headers') or s.get('bearer_token_env_var') else 'no'}"
            else:
                args = [a for a in s.get("args", []) if not SECRET_FLAG.match(str(a))]
                if "--python" in args:
                    i = args.index("--python"); del args[i:i + 2]
                envk = sorted(set(k for k in s.get("env", {}) if k != "PATH") | set(s.get("env_vars", [])) |
                              {f.group(1).upper().replace("-", "_") for a in s.get("args", []) if (f := SECRET_FLAG.match(str(a)))})
                m[f"{prefix}:{n}"] = f"{Path(s.get('command', '')).name} {' '.join(map(str, args))} env={','.join(envk)}"
    srv("claude-mcp", (jload(repo / ".mcp.json") or {}).get("mcpServers", {}) | (jload(home / ".claude.json") or {}).get("mcpServers", {}))
    t1, t2 = tload(home / ".codex/config.toml") or {}, tload(repo / ".codex/config.toml") or {}
    srv("codex-mcp", {n: s for n, s in (t1.get("mcp_servers", {}) | t2.get("mcp_servers", {})).items() if n not in HOST_MCP})
    for k in CODEX_PERSON_KEYS | CODEX_POSTURE_KEYS:
        if k in t1:
            m[f"codex:{k}"] = json.dumps(t1[k], sort_keys=True)
    for host, d in (("claude", home / ".claude/skills"), ("codex", home / ".agents/skills"), ("codex", home / ".codex/skills")):
        for e in d.glob("*/SKILL.md") if d.is_dir() else []:
            if e.parent.name in PERSON_SKILLS:
                m[f"skill:{host}:{e.parent.name}"] = "present"
    return m


def measure(a: dict, b: dict) -> dict:
    keys = sorted(set(a) | set(b))
    rows = [{"key": k, "real": a.get(k), "restored": b.get(k),
             "status": "match" if a.get(k) == b.get(k) else ("gap" if k not in b else "extra" if k not in a else "differs")} for k in keys]
    for r in rows:
        # Permission rules are unioned across scopes, so a rule that only changed file has the same effect.
        if r["status"] == "differs" and r["key"].startswith(("perm:", "ask:")):
            r["status"] = "moved"
    count = {}
    for r in rows:
        count[r["status"]] = count.get(r["status"], 0) + 1
    return {"count": count, "rows": rows}


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("inventory", "snapshot", "restore", "measure"):
        p = sub.add_parser(c)
        p.add_argument("--home", type=Path, required=True)
        p.add_argument("--repo", type=Path, required=True)
        if c == "snapshot":
            p.add_argument("--out", type=Path, required=True)
        if c == "restore":
            p.add_argument("--snap", type=Path, required=True)
            p.add_argument("--env", default="local")
            p.add_argument("--secrets", type=Path)
        if c == "measure":
            p.add_argument("--home2", type=Path, required=True)
            p.add_argument("--repo2", type=Path, required=True)
    a = ap.parse_args()
    if a.cmd == "inventory":
        res = inventory(a.home, a.repo)
    elif a.cmd == "snapshot":
        res = snapshot(a.home, a.repo, a.out)
    elif a.cmd == "restore":
        res = restore(a.snap, a.home, a.repo, a.env, a.secrets)
    else:
        res = measure(meaning(a.home, a.repo), meaning(a.home2, a.repo2))
    json.dump(res, sys.stdout, indent=1, ensure_ascii=False)
    print()


if __name__ == "__main__":
    main()
