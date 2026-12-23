"""Host pointers: the only writes loome makes outside its install root.

Pointers are stateless. They are never recorded in the ledger; every run
recomputes them from the declarations (`pointers.json` in adapter and format
packages) plus the scope, and finds the existing ones on disk by their
target or marker:

  symlink         a symlink in a declared skills dir whose target lies inside
                  the install root (expanded from `skill-links`), or a mirror
                  symlink to a host's hooks file (from `hook_links`)
  json-list-item  an item inside a list in a JSON file: with "match": "value"
                  (default) the item equals a declared value; with
                  "match": "command" any item whose "command" string runs
                  something inside the install root (e.g. a hook entry)
  git-config      a local git config key whose value is a declared value
  gitignore-line  the `/.loome/local/` line directly under the `# loome` marker
  toml-table      a table in a TOML file (e.g. one MCP server) that the
                  adapter's owns_mcp() recognises by its launcher command
  json-member     a member of an object in a JSON file (e.g. one MCP server
                  under "mcpServers"), recognised the same way
  managed-file    a whole file whose first line is the loome header
  agents-md       the `<!-- loome -->` ... `<!-- /loome -->` block in a rules
                  file (AGENTS.md and the like); written when the install's
                  config/loome.json sets "agents_md": true (the template of a
                  new install does) or the file does not exist yet; a file
                  without the key stays off

Some declarations expand into those records instead of naming one directly:

  hook            a hook on one of the common events, declared by any package
  hook-host       where a host keeps hooks and how common events map to its
                  event names; every hook becomes one json-list-item per host
  hook-trust      the host only runs hooks the user trusted; the adapter's
                  module writes trust records for loome's own hook entries
                  (toml-table records), recomputed from their final layout
  mcp-host        where a host keeps MCP servers; the adapter's module renders
                  the servers from the install's config/connectors.json
                  into tables (TOML) or members (a .json file) and
                  recognises its own
  permissions-host
                  where a host keeps permission rules; the adapter's
                  render_permissions() turns the merged policy (see
                  permissions.py) into json-list-items under "path" (a .json
                  file) or the lines of one managed-file (any other file).
                  Rules are short strings users often write themselves, so
                  these items are recognised by the install's record of the
                  rules it wrote (permission-rules.json next to the ledger,
                  so a repo install commits it with its host files), not by
                  value: a user's identical rule is left alone. Only when the
                  record is missing from an existing install are rules that
                  match the current policy taken back as loome's
  posture-host    where a host keeps its permission mode, sandbox and network
                  settings (user scope); the adapter's render_posture()
                  turns the posture of the environment the last restore
                  applied (see posture.py) into json-members of a .json file
                  (recognised via posture-values.json next to the ledger),
                  owned json-list-items rendered as ("list", path, item)
                  (recorded like rules in permission-rules.json), or the
                  lines of a managed-file whose name holds `{env}` (one
                  file per environment, found by its header; toml-keys for
                  default_file also go into posture-values.json)
  parallelism-host
                  where a host keeps its concurrency and multi-agent settings
                  (user scope); the adapter's render_parallelism(level, ctx)
                  turns the install's `parallelism` (`max`, `conservative`,
                  `off`; default `max`) into json-members or toml-keys,
                  recognised by the install's record of the values it wrote
                  (parallelism-values.json next to the ledger)

Install removes the pointers it finds that are no longer desired and writes
the missing ones; uninstall removes every pointer it finds.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import tomllib
from pathlib import Path

from . import extensions, ledger, mcp_config, permissions
from .common import (
    resolve_state_root,
    CONFIG_FILE,
    INSTALLED_GROUPS,
    USER_NAME,
    LoomeError,
    Scope,
    dump_json,
    git,
    is_excluded,
    is_ignored,
    rmdir_empty,
    safe_git,
    write_atomic,
)

MARKER = "# loome"
LOCAL_IGNORE_LINE = "/.loome/local/"
LOCAL_PROBE = ".loome/local/.probe"
SCOPES = ("user", "repo")
MANAGED_HEADER = "Generated by loome install; do not edit. Changes are overwritten."
# Spec Kit's common hook events (docs/decisions.md 2026-11-26); hosts map them.
COMMON_EVENTS = ("session_start", "pre_tool_use", "post_tool_use",
                 "post_tool_use_failure", "permission_request",
                 "user_prompt_submit", "stop", "session_end")
# The optional AGENTS.md block (docs/decisions.md 2026-11-27): one line on when
# to use loome plus a link to the router, between these markers.
BLOCK_BEGIN = "<!-- loome -->"
BLOCK_END = "<!-- /loome -->"
BLOCK_RE = re.compile(r"^<!-- loome -->\r?\n.*?^<!-- /loome -->(?:\r?\n|\Z)", re.M | re.S)
MARKER_RE = re.compile(r"^<!-- /?loome -->", re.M)
BLOCK_TEXT = ("This environment uses loome. Before starting a task, read `{router}` and follow "
              "it: it holds the always-on rules and says which skill to use for what (to read or control "
              "flows with the CLI, use the `controlling-flows` skill).")
ROUTER = "{loome}/core/router.md"


# --- declarations -----------------------------------------------------------


def load_specs(tree: Path, scope: Scope) -> list[dict]:
    """Pointer specs declared in a source tree or an install root, for scope."""
    out = []
    if not tree.is_dir():
        return out
    for group in INSTALLED_GROUPS:
        for path in sorted((tree / group).rglob("pointers.json")):
            rel = path.relative_to(tree)
            if is_excluded(rel):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise LoomeError(f"{rel}: {exc}") from exc
            for spec in data.get("pointers", []):
                if scope.kind in spec.get("scopes", list(SCOPES)):
                    out.append(dict(spec, declared_by=rel.parent.as_posix(),
                                    module=data.get("module"), tree=str(tree)))
    return out


def load_module(tree: Path, spec: dict):
    """The adapter module a spec's package names in its pointers.json, or None."""
    mod_name = spec.get("module")
    if not mod_name:
        return None
    if not isinstance(mod_name, str):
        raise LoomeError(f"{spec['declared_by']}: module must be a string")
    root_res = Path(spec.get("tree", tree)).resolve()
    base = (root_res / spec["declared_by"]).resolve()
    if not base.is_relative_to(root_res):
        raise LoomeError(f"{spec['declared_by']}: module path escapes tree")
    path = (base / mod_name).resolve()
    if not path.is_relative_to(base) or not path.is_file():
        raise LoomeError(f"{spec['declared_by']}: module {mod_name} not found")
    name = "loome_adapter_" + re.sub(r"\W", "_", spec["declared_by"])
    mod_spec = importlib.util.spec_from_file_location(name, path)
    if mod_spec is None or mod_spec.loader is None:
        raise LoomeError(f"{spec['declared_by']}: module {mod_name} not found")
    mod = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(mod)
    return mod


def adapter_modules(tree: Path, scope: Scope) -> list:
    """(declared_by, module) for every package that names a module."""
    seen = {}
    for spec in load_specs(tree, scope):
        if spec.get("module") and spec["declared_by"] not in seen:
            seen[spec["declared_by"]] = load_module(tree, spec)
    return sorted(seen.items())


def host_file(spec: dict, scope: Scope, path: str | None = None) -> str:
    """A spec's host path; `dir_env` relocates it in the user scope.

    "dir_env": {"TOOL_HOME": ".tool"} means: for a user install, when
    $TOOL_HOME is set, a path under .tool/ lives under $TOOL_HOME instead.
    The value may also map several prefixes: {"VAR": {".tool": "", ".tool.json": ".tool.json"}}
    puts .tool/x at $VAR/x and .tool.json at $VAR/.tool.json.
    `file` may be {"user": ..., "repo": ...} when the host uses different files per scope.
    The result is relative to the scope's host, or absolute.
    """
    path = path if path is not None else spec["file"]
    if isinstance(path, dict):
        path = path.get(scope.kind)
        if not path:
            raise LoomeError(f"{spec.get('declared_by')}: no file for the {scope.kind} scope")
    if scope.kind != "user":
        return path
    for var, mapping in (spec.get("dir_env") or {}).items():
        value = os.environ.get(var)
        if not value:
            continue
        if isinstance(mapping, str):
            mapping = {mapping: ""}
        for prefix, sub in mapping.items():
            prefix = prefix.rstrip("/")
            if path == prefix or path.startswith(prefix + "/"):
                base = Path(value).expanduser().resolve()
                return str(base / sub / path[len(prefix):].lstrip("/")).rstrip("/")
    return path


def shell_ref(spec: dict, scope: Scope) -> str:
    """How a host's shell commands refer to the install root ({loome} in commands)."""
    return (spec.get("ref") or {}).get(scope.kind, scope.ref)


def adapter_context(scope: Scope, spec: dict | None = None) -> dict:
    """What adapter modules get to know about an install."""
    return {"kind": scope.kind, "root": str(scope.root), "host": str(scope.host),
            "ref": shell_ref(spec or {}, scope)}


def skills_in(tree: Path) -> list[str]:
    """Skill directories (relative to tree) found in the installed groups."""
    found = []
    for group in INSTALLED_GROUPS:
        for path in sorted((tree / group).rglob("SKILL.md")):
            rel = path.relative_to(tree)
            if not is_excluded(rel):
                found.append(rel.parent.as_posix())
    for skill in found:
        name = _frontmatter_name(tree / skill / "SKILL.md")
        if name != Path(skill).name:
            raise LoomeError(f"{skill}/SKILL.md: frontmatter name {name!r} must equal the "
                             f"directory name {Path(skill).name!r} (hosts match the link name)")
    names = [Path(s).name for s in found]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise LoomeError(f"duplicate skill names: {', '.join(dupes)}")
    return found


def user_skills(scope: Scope, loome_skills: list[str], base: Path | None = None) -> list[str]:
    """The user's own skills in a user install, relative to the install root.

    Enabled `skill` extensions of the person layer (<root>/user/skills/<name>/)
    and recovered `external` skills (<root>/local/external/<name>/...), see
    extensions.py. `base` checks another person layer's skills dir instead
    (restore validates before landing). The `hosts` of each is in
    user_skill_hosts().
    """
    if scope.kind != "user":
        return []
    taken = {Path(s).name for s in loome_skills}
    if base is not None:
        exts = {n: e for n, e in extensions.collect(base.parent, scope.root).items()
                if e["kind"] == "skill"}
    else:
        exts = {n: e for n, e in extensions.active(scope).items()
                if e["kind"] == "skill"
                or (e["kind"] == "external" and e.get("of", "skill") == "skill")}
    found = []
    for name, e in sorted(exts.items()):
        path = e["path"]
        if e["kind"] == "skill" and not (path / "SKILL.md").is_file():
            continue
        rel = (f"{USER_NAME}/skills/{name}" if base is not None
               else path.relative_to(scope.root).as_posix())
        if path.name != name:
            raise LoomeError(f"{rel}: an external skill's directory must be named {name!r}")
        if _frontmatter_name(path / "SKILL.md") != name:
            raise LoomeError(f"{rel}/SKILL.md: frontmatter name must equal the directory name")
        kind = _frontmatter_kind(path / "SKILL.md")
        if e["kind"] == "skill" and kind not in (None, "user"):
            # Where a skill lives is its kind; the tag must not say otherwise.
            raise LoomeError(f"{rel}/SKILL.md: metadata.loome-kind is {kind!r}, but a skill in "
                             "the person layer is a user skill (set it to user or leave it out)")
        if name in taken:
            raise LoomeError(f"{rel}: a loome skill already has the name {name!r}")
        found.append(rel)
    return found


def user_skill_hosts(scope: Scope) -> dict:
    """Skill name -> the hosts a user skill is limited to (absent: all)."""
    return {n: e["hosts"] for n, e in extensions.active(scope).items()
            if e.get("hosts") is not None}


def spec_hosts(spec: dict, specs: list[dict]) -> set:
    """The host adapters a pointer spec serves: its own adapter, or for a shared
    format every adapter that declares `uses-format` for it."""
    parts = spec["declared_by"].split("/")
    if parts[0] == "adapters" and len(parts) > 1:
        return {parts[1]}
    fmt = parts[-1]
    return {s["declared_by"].split("/")[1] for s in specs
            if s.get("kind") == "uses-format" and s.get("format") == fmt
            and s["declared_by"].startswith("adapters/")}


def _frontmatter_name(path: Path) -> str | None:
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(r"name:\s*(.*?)\s*$", line)
        if m:
            return m.group(1).strip("'\"")
    return None


def _frontmatter_kind(path: Path) -> str | None:
    """metadata.loome-kind in a SKILL.md frontmatter, or None."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(r"\s+loome-kind:\s*(.*?)\s*$", line)
        if m:
            return m.group(1).strip("'\"")
    return None


def _frontmatter_parallelism(path: Path) -> set[str] | None:
    """metadata.loome-parallelism in a SKILL.md frontmatter (comma-separated tiers), or None."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(r"\s+loome-parallelism:\s*(.*?)\s*$", line)
        if m:
            raw = m.group(1).strip("'\"[] ")
            levels = {part.strip().strip("'\"") for part in raw.split(",") if part.strip()}
            bad = sorted(levels - set(PARALLELISM_LEVELS))
            if bad:
                raise LoomeError(f"{path}: unknown loome-parallelism value(s) {', '.join(bad)}")
            return levels or None
    return None


def _skill_adapter_host(skill: str) -> str | None:
    """Adapter host name for a skill living under adapters/<host>/..., else None."""
    parts = skill.split("/")
    return parts[1] if len(parts) > 2 and parts[0] == "adapters" else None


def _expand_value(value, scope: Scope):
    if isinstance(value, str):
        return value.replace("{loome}", scope.ref).replace("{loome_root}", str(scope.root))
    if isinstance(value, list):
        return [_expand_value(v, scope) for v in value]
    if isinstance(value, dict):
        return {k: _expand_value(v, scope) for k, v in value.items()}
    return value


def _command_pattern(scope: Scope, specs: list[dict] = ()) -> re.Pattern:
    """Matches a command that refers to a path inside this install root.

    Besides the built-in forms, every `ref` a spec declares for this scope
    (e.g. a host's project-dir variable followed by /.loome) counts.
    """
    refs = [re.escape(str(scope.root) + "/")]
    refs += sorted({re.escape(r + "/") for s in specs
                    for k, r in (s.get("ref") or {}).items() if k == scope.kind})
    if scope.kind == "user":
        refs += [re.escape("~/.loome/"), re.escape("$HOME/.loome/"), re.escape("${HOME}/.loome/")]
    else:
        # A repo-relative .loome/ path that is not part of ~/.loome/ or $HOME/.loome/.
        refs.append(r"(?:^|[\s\"'=])\.loome/")
    return re.compile("|".join(refs))


def command_pattern(scope: Scope, tree: Path) -> re.Pattern:
    return _command_pattern(scope, load_specs(tree, scope))


def commands_in(item) -> list[str]:
    return _commands(item)


def _commands(item) -> list[str]:
    """Every string stored under a "command" key, at any depth."""
    out = []
    if isinstance(item, dict):
        for k, v in item.items():
            if k == "command" and isinstance(v, str):
                out.append(v)
            else:
                out.extend(_commands(v))
    elif isinstance(item, list):
        for v in item:
            out.extend(_commands(v))
    return out


def desired(tree: Path, scope: Scope, found: list[dict]) -> list[dict]:
    """Pointers that tree (source or install root) wants for scope.

    `found` is what discover() returned; it decides whether loome's own
    ignore line is still needed when another rule already ignores local/.
    """
    out = []
    skills = skills_in(tree)
    skills += user_skills(scope, skills)
    limits = user_skill_hosts(scope)
    specs = load_specs(tree, scope)
    hooks = [s for s in specs if s.get("kind") == "hook"]
    user_hooks = extensions.hook_specs(scope)
    taken = {h.get("id") for h in hooks}
    for h in user_hooks:
        if h["id"].split(":", 1)[1] in taken:
            raise LoomeError(f"user hook {h['id'].split(':', 1)[1]!r}: "
                             "a loome hook already has this id")
    hooks += user_hooks
    for spec in specs:
        kind = spec.get("kind")
        if kind == "hook":
            if spec.get("event") not in COMMON_EVENTS:
                raise LoomeError(f"{spec['declared_by']}: unknown hook event {spec.get('event')!r}"
                                 f" (common events: {', '.join(COMMON_EVENTS)})")
            ids = [h.get("id") for h in hooks if h.get("id")]
            if spec.get("id") and ids.count(spec["id"]) > 1:
                raise LoomeError(f"{spec['declared_by']}: hook id {spec['id']!r} declared twice")
        elif kind == "hook-host":
            host = spec_hosts(spec, specs)
            out.extend(_hook_records(tree, spec, [h for h in hooks if h.get("user_hosts") is None
                                                  or host & set(h["user_hosts"])], scope))
        elif kind == "mcp-host":
            out.extend(_mcp_records(tree, spec, scope))
        elif kind == "permissions-host":
            owned = _owned(scope) | {_rule_id(r) for r in _legacy_records(spec, scope)}
            adopt = _record_lost(scope)
            theirs = _users_rule_keys(tree, spec, scope, owned)
            for rec in permission_records(tree, spec, scope):
                if rec["kind"] == "json-list-item" and not adopt and (
                        (_rule_id(rec) not in owned and _on_disk(scope, rec))
                        or theirs(rec)):
                    continue  # the user's own rule (in any spelling): already in effect, stays theirs
                out.append(rec)
        elif kind == "posture-host":
            owned = _owned(scope, POSTURE_RECORD)
            owned_items = _owned(scope)
            # A list loome wrote whole (an older rendering) goes away: its items are not the user's.
            whole = [json.loads(r) for r in owned]
            emitted_items: set[str] = set()
            for rec in host_records(tree, spec, scope):
                if rec["kind"] == "json-list-item":
                    rid = _rule_id(rec)
                    held = any(f == rec["file"] and p == rec["path"] and isinstance(v, list)
                               and rec["value"] in v for f, p, v in whole)
                    if rid not in owned_items and _on_disk(scope, rec) and not held:
                        continue  # the user's own item, as recorded: stays theirs
                    if rid in emitted_items:
                        continue
                    emitted_items.add(rid)
                elif _rule_id(rec) not in owned \
                        and _json_value(scope, rec["file"], rec["path"]) == json.dumps(rec["value"]):
                    continue  # the user's own setting: stays theirs
                out.append(rec)
            for rec in posture_records(tree, spec, scope):
                if rec["kind"] == "json-list-item":
                    rid = _rule_id(rec)
                    if rid in emitted_items or (rid not in owned_items and _on_disk(scope, rec)):
                        continue  # already emitted by hosts, or the user's own identical item
                    emitted_items.add(rid)
                    out.append(rec)
                    continue
                current = (_json_value if rec["kind"] == "json-member" else _toml_value)(
                    scope, rec["file"], rec["path"]) if rec["kind"] in ("json-member", "toml-key") else None
                if current is not None and _rule_id(rec) not in owned \
                        and current == json.dumps(rec["value"]):
                    continue  # the user's own identical setting: already in effect, stays theirs
                out.append(rec)
        elif kind == "parallelism-host":
            owned = _owned(scope, PARALLELISM_RECORD)
            for rec in parallelism_records(tree, spec, scope):
                current = (_json_value if rec["kind"] == "json-member" else _toml_value)(
                    scope, rec["file"], rec["path"])
                if current is not None and _rule_id(rec) not in owned \
                        and current == json.dumps(rec["value"]):
                    continue  # the user's own identical setting: already in effect, stays theirs
                out.append(rec)
        elif kind == "hook-trust":
            pass  # needs the hook records; computed below
        elif kind == "uses-format":
            pass  # read by spec_hosts()
        elif kind == "managed-file":
            out.append({"kind": kind, "file": host_file(spec, scope),
                        "content": _managed_content(spec, scope)})
        elif kind == "agents-md":
            rec = _agents_md_record(spec, scope)
            if rec:
                out.append(rec)
        elif kind == "skill-links":
            base = host_file(spec, scope, spec["dir"]).rstrip("/")
            served = spec_hosts(spec, specs)
            level = parallelism_level(scope)
            for skill in skills:
                owner_host = _skill_adapter_host(skill)
                if owner_host is not None and served != {owner_host}:
                    continue
                skill_md = tree / skill / "SKILL.md"
                if not skill_md.is_file():
                    skill_md = scope.root / skill / "SKILL.md"
                if skill_md.is_file():
                    allowed_tiers = _frontmatter_parallelism(skill_md)
                    if allowed_tiers is not None and level not in allowed_tiers:
                        continue
                hosts = limits.get(Path(skill).name)
                if hosts is not None and not served & set(hosts):
                    continue
                link = f"{base}/{Path(skill).name}"
                target = os.path.relpath(scope.root / skill, (scope.host / link).parent)
                out.append({"kind": "symlink", "path": link, "target": target})
        elif kind == "json-list-item":
            out.append({"kind": kind, "file": host_file(spec, scope), "path": list(spec["path"]),
                        "value": _expand_value(spec["value"], scope)})
        elif kind == "git-config":
            out.append({"kind": kind, "key": spec["key"],
                        "value": _expand_value(spec["value"], scope)})
        else:
            raise LoomeError(f"{spec['declared_by']}: unknown pointer kind {kind!r}")
    for spec in specs:
        if spec.get("kind") == "hook-trust":
            out.extend(_trust_records(spec, specs, scope, out))
    if scope.kind == "repo":
        ours = any(r["kind"] == "gitignore-line" for r in found)
        if ours or not is_ignored(scope.host, LOCAL_PROBE):
            out.append({"kind": "gitignore-line", "file": ".gitignore", "line": LOCAL_IGNORE_LINE})
    seen = set()
    for rec in out:
        k = key(rec)
        if k in seen:
            raise LoomeError(f"pointer declared twice: {describe(rec)}")
        seen.add(k)
    return out


def _hook_link_specs(tree: Path, host: dict, scope: Scope) -> list[tuple[str, str]]:
    """Optional symlink mirrors of a hook-host's hooks file, returned by its adapter module."""
    mod = load_module(tree, host)
    fn = getattr(mod, "hook_links", None)
    if fn is None:
        return []
    hooks_file = host_file(host, scope)
    ctx = dict(adapter_context(scope, host), host_name=Path(host["declared_by"]).name)
    expected = (scope.host / hooks_file).resolve()
    host_res = scope.host.resolve()
    out: list[tuple[str, str]] = []
    for link_path, target in fn(hooks_file, ctx):
        lp = Path(link_path)
        if not lp.parts or lp.is_absolute() or ".." in lp.parts:
            raise LoomeError(f"{host['declared_by']}: hook_links path must be relative to host: {link_path!r}")
        full = scope.host / lp
        parent_res = full.parent.resolve()
        if not parent_res.is_relative_to(host_res):
            raise LoomeError(f"{host['declared_by']}: hook_links path escapes host: {link_path!r}")
        if (parent_res / lp.name) == expected:
            raise LoomeError(f"{host['declared_by']}: hook_links path cannot target hooks file itself: {link_path!r}")
        if not _same_target(expected, full.parent, target):
            raise LoomeError(f"{host['declared_by']}: hook_links target {target!r} must resolve to {hooks_file!r}")
        out.append((lp.as_posix(), target))
    return out


def _hook_records(tree: Path, host: dict, hooks: list[dict], scope: Scope) -> list[dict]:
    """One host list entry per hook whose common event the host maps.

    Events the host has no counterpart for are skipped (see the adapter README).
    A host's "skip_hooks" lists hook ids it does not register (see its README).
    When the host adapter's module defines render_hook(hook, event, ctx), it
    produces the list entry instead of the default {matcher, hooks} shape.
    When the module defines hook_links(hooks_file, ctx), each returned
    (link_path, target) pair becomes a symlink mirroring hooks_file.
    """
    out = []
    ref = shell_ref(host, scope)
    skip = set(host.get("skip_hooks") or ())
    mod = load_module(tree, host)
    render = getattr(mod, "render_hook", None)
    host_name = Path(host["declared_by"]).name
    ctx = dict(adapter_context(scope, host), host_name=host_name) if render is not None else None
    for hook in hooks:
        event = host["events"].get(hook["event"])
        if not event or hook.get("id") in skip:
            continue
        if render is not None:
            value = render(hook, event, ctx)
        else:
            cmd = hook["command"].replace("{loome}", ref).replace("{host}", host_name)
            handler = {"type": "command", "command": cmd}
            if "timeout" in hook:
                handler["timeout"] = hook["timeout"]
            value = {"matcher": hook["matcher"]} if hook.get("matcher") else {}
            value["hooks"] = [handler]
        out.append({"kind": "json-list-item", "file": host_file(host, scope),
                    "path": [*host["path"], event], "value": value})
    if out:
        for link_path, target in _hook_link_specs(tree, host, scope):
            out.append({"kind": "symlink", "path": link_path, "target": target, "keep_dir": True})
    return out


def _trust_host(spec: dict, specs: list[dict]) -> dict:
    """The hook-host a hook-trust spec belongs to (same package, same tree)."""
    for s in specs:
        if (s.get("kind") == "hook-host" and s["declared_by"] == spec["declared_by"]
                and s.get("tree") == spec.get("tree")):
            return s
    raise LoomeError(f"{spec['declared_by']}: hook-trust needs a hook-host in the same package")


def _trust_module(spec: dict):
    mod = load_module(Path(spec["tree"]), spec)
    needed = ("trust_config", "trust_entry", "parse_trust_key")
    if mod is None or not all(hasattr(mod, f) for f in needed):
        raise LoomeError(f"{spec['declared_by']}: hook-trust needs a module with "
                         + ", ".join(f"{f}()" for f in needed))
    return mod


def _hooks_doc(scope: Scope, host: dict) -> dict:
    try:
        return _read_json(scope.host / host_file(host, scope))
    except ValueError:
        return {}


def _event_list(doc: dict, host: dict, event: str) -> list:
    try:
        return _json_list(doc, [*host["path"], event], create=False) or []
    except ValueError:
        return []


def _trust_layout(doc: dict, host: dict, event: str, pattern) -> tuple[list, list, dict]:
    """(current list, indices of loome entries, user index -> index after install).

    Install removes loome's entries and appends them after the user's, so
    user entries close up at the front, in order.
    """
    lst = _event_list(doc, host, event)
    ours = [i for i, x in enumerate(lst) if any(pattern.search(c) for c in _commands(x))]
    users = [i for i in range(len(lst)) if i not in ours]
    return lst, ours, {old: new for new, old in enumerate(users)}


def _trust_context(spec: dict, specs: list[dict], scope: Scope):
    host = _trust_host(spec, specs)
    mod = _trust_module(spec)
    ctx = adapter_context(scope, host)
    # The adapter knows the exact path string the host uses in its keys.
    hooks_file = (mod.trust_hooks_path(ctx) if hasattr(mod, "trust_hooks_path")
                  else str(scope.host / host_file(host, scope)))
    config = mod.trust_config(ctx)
    try:
        hooks = toml_load(Path(config)).get("hooks", {})
        state = hooks.get("state", {}) if isinstance(hooks, dict) else None
        if not isinstance(state, dict):
            state = None
    except ValueError:
        state = None
    return host, mod, hooks_file, config, state


def hook_selector(scope: Scope, trees: list[Path]):
    """Match only hook slots declared by a host, their symlink mirrors, and trust tables."""
    specs = [s for t in trees for s in load_specs(t, scope)]
    slots = {(host_file(s, scope), (*s["path"], event))
             for s in specs if s.get("kind") == "hook-host" for event in s["events"].values()}
    link_paths = {lp for s in specs if s.get("kind") == "hook-host"
                  for lp, _ in _hook_link_specs(Path(s["tree"]), s, scope)}
    configs = {_trust_context(s, specs, scope)[3] for s in specs if s.get("kind") == "hook-trust"}

    def selected(rec: dict) -> bool:
        if rec["kind"] == "json-list-item":
            return (rec["file"], tuple(rec["path"])) in slots
        if rec["kind"] == "symlink":
            return rec["path"] in link_paths
        return (rec["kind"] == "toml-table" and rec["file"] in configs
                and rec["path"][:2] == ["hooks", "state"])

    return selected


_SCRIPT_TOKEN = re.compile(r'([^\s"\';&|]+)')
_EXT_HOOK_ARG = re.compile(r'["\']?\s+ext-hook\s+([^\s"\';&|]+)')


def _hook_identity(group: dict, pattern: re.Pattern) -> tuple[str, ...] | None:
    """Stable script-level identity of a loome hook group for matching edited commands."""
    ids = []
    for cmd in _commands(group):
        first = None
        ext_ident = None
        for m in pattern.finditer(cmd):
            rest = cmd[m.end():]
            tok = _SCRIPT_TOKEN.match(rest)
            if not tok:
                continue
            ident = tok.group(1)
            if first is None:
                first = ident
            if ident == "install/loome.py":
                ext = _EXT_HOOK_ARG.match(rest[tok.end():])
                if ext:
                    ext_ident = f"{ident}:ext-hook:{ext.group(1)}"
                    break
        chosen = ext_ident or first
        if not chosen:
            return None
        ids.append(chosen)
    return tuple(ids) if ids else None


def _trust_records(spec: dict, specs: list[dict], scope: Scope, records: list[dict]) -> list[dict]:
    """Trust records for the hook entries at the positions they will have.

    loome's own entries get a record with their current hash (keeping a
    user's `enabled`). A user entry that install moves to another index
    keeps its record, moved to the new key, so it stays trusted.
    """
    host, mod, hooks_file, config, state = _trust_context(spec, specs, scope)
    state = state or {}
    pattern = _command_pattern(scope, specs)
    doc = _hooks_doc(scope, host)
    out = []

    def record(key_, value):
        out.append({"kind": "toml-table", "file": config,
                    "path": ["hooks", "state", key_], "value": value})

    for event in host["events"].values():
        lst, ours, moved = _trust_layout(doc, host, event, pattern)
        for old, new in moved.items():
            for h in range(len(lst[old].get("hooks", [])) if isinstance(lst[old], dict) else 0):
                old_key = mod.trust_entry(event, old, h, lst[old], hooks_file)[0]
                if old != new and isinstance(state.get(old_key), dict):
                    record(mod.trust_entry(event, new, h, lst[old], hooks_file)[0],
                           state[old_key])
        mine = [r["value"] for r in records if r["kind"] == "json-list-item"
                and r["file"] == host_file(host, scope) and r["path"] == [*host["path"], event]]
        # Match existing loome groups first by exact content, then by script identity for
        # in-place edits; brand-new hooks never inherit `enabled` from shifted or user slots.
        prev_for: list[int | None] = [None] * len(mine)
        claimed: set[int] = set()
        for i, group in enumerate(mine):
            o = next((idx for idx in ours if idx not in claimed and lst[idx] == group), None)
            if o is not None:
                prev_for[i] = o
                claimed.add(o)
        our_ids = {idx: _hook_identity(lst[idx], pattern) for idx in ours if idx not in claimed}
        for i, group in enumerate(mine):
            if prev_for[i] is not None:
                continue
            ident = _hook_identity(group, pattern)
            if ident is None:
                continue
            o = next((idx for idx in ours if idx not in claimed and our_ids.get(idx) == ident), None)
            if o is not None:
                prev_for[i] = o
                claimed.add(o)
        for i, group in enumerate(mine):
            prev = prev_for[i]
            for h, _handler in enumerate(group["hooks"]):
                state_key, table = mod.trust_entry(event, len(moved) + i, h, group, hooks_file)
                old = state.get(mod.trust_entry(event, prev, h, group, hooks_file)[0]) if prev is not None else None
                if isinstance(old, dict) and "enabled" in old:
                    table = dict(table, enabled=old["enabled"])
                record(state_key, table)
    return out


def connector_tables(tree: Path, scope: Scope) -> set:
    """Top-level TOML tables that hold rendered connectors."""
    return {s["table"] for s in load_specs(tree, scope) if s.get("kind") == "mcp-host"}


def trust_problems(tree: Path, scope: Scope, uninstall: bool) -> list[str]:
    """Conflicts when user hooks would move but their trust cannot follow."""
    specs = load_specs(tree, scope)
    pattern = _command_pattern(scope, specs)
    out = []
    for spec in specs:
        if spec.get("kind") != "hook-trust":
            continue
        host, _mod, _hooks_file, config, state = _trust_context(spec, specs, scope)
        if state is not None:
            continue
        doc = _hooks_doc(scope, host)
        if any(moved.get(i, i) != i for event in host["events"].values()
               for moved in [_trust_layout(doc, host, event, pattern)[2]] for i in moved):
            out.append(f"{config}: cannot be read as TOML, so the trust of your hooks that "
                       f"move when loome's entries are {'removed' if uninstall else 'rewritten'} "
                       "cannot follow them; fix the file first")
    return out


def kept_user_trust(tree: Path, scope: Scope) -> list[dict]:
    """On uninstall: the user's trust records, re-keyed to where their hooks
    move once loome's entries are gone. They are the user's, so they stay."""
    specs = load_specs(tree, scope)
    out = []
    for spec in specs:
        if spec.get("kind") == "hook-trust":
            out.extend(_trust_records(spec, specs, scope, []))
    return out


def _mcp_records(tree: Path, spec: dict, scope: Scope, servers: dict | None = None) -> list[dict]:
    """Tables (or JSON members) the adapter renders from MCP server declarations.

    `servers` defaults to the install's config/connectors.json; restore passes a
    clone's project connectors instead.
    """
    servers = mcp_config.load(scope) if servers is None else servers
    if not servers:
        return []
    mod = load_module(tree, spec)
    if mod is None or not (hasattr(mod, "render_mcp") and hasattr(mod, "owns_mcp")):
        raise LoomeError(f"{spec['declared_by']}: mcp-host needs a module with render_mcp() "
                         "and owns_mcp()")
    try:
        tables = mod.render_mcp(servers, adapter_context(scope, spec))
    except ValueError as exc:
        raise LoomeError(f"{spec['declared_by']}: {exc}") from exc
    file = host_file(spec, scope)
    kind = "json-member" if file.endswith(".json") else "toml-table"
    return [{"kind": kind, "file": file, "path": [spec["table"], name], "value": table}
            for name, table in sorted(tables.items())]


def permission_records(tree: Path, spec: dict, scope: Scope, policy: dict | None = None) -> list[dict]:
    """The host rules the adapter renders from a permission policy.

    `policy` defaults to the merged policy tree has for scope (permissions.load).
    """
    policy = permissions.load(tree, scope) if policy is None else policy
    mod = load_module(tree, spec)
    if mod is None or not hasattr(mod, "render_permissions"):
        raise LoomeError(f"{spec['declared_by']}: permissions-host needs a module with "
                         "render_permissions()")
    ctx = adapter_context(scope, spec)
    if scope.kind == "user":
        from . import posture as posture_mod, repos as repos_mod  # noqa: PLC0415
        loosen = extensions.environment(scope.root).get("env") == posture_mod.LOOSEN_ENV
        ctx["may_loosen"] = loosen
        ctx["state_dir"] = str(resolve_state_root(scope)[0])
        mapped = []
        if loosen:
            home = Path(os.path.expanduser("~")).resolve()
            for p, entries in repos_mod.load(scope.root).items():
                if not (isinstance(p, str) and p.startswith("/") and entries and Path(p).is_dir()):
                    continue
                rp = Path(p).resolve()
                # Never open $HOME or an ancestor, which would expose ~/.ssh, ~/.aws, etc.
                if rp == home or rp in home.parents or rp == Path("/"):
                    continue
                mapped.append(p)
        ctx["mapped_projects"] = sorted(mapped)
    try:
        rendered = mod.render_permissions(_expand_value(policy, scope), ctx)
    except ValueError as exc:
        raise LoomeError(f"{spec['declared_by']}: {exc}") from exc
    file = host_file(spec, scope)
    if not file.endswith(".json"):
        lines = [f"{spec.get('comment', '#')} {MANAGED_HEADER}", *rendered]
        return [{"kind": "managed-file", "file": file, "content": "\n".join(lines) + "\n"}]
    out, seen = [], set()
    for list_key, values in rendered.items():
        for value in values:
            if (list_key, value) not in seen:
                seen.add((list_key, value))
                out.append({"kind": "json-list-item", "file": file,
                            "path": [*spec["path"], list_key], "value": value, "owned": True})
    return out


def _users_rule_keys(tree: Path, spec: dict, scope: Scope, owned: set):
    """A test: does the user's own rule (not loome's) already say this in another spelling?
    The adapter's rule_key() names the spellings of one rule (Claude: `Bash(x *)` and
    `Bash(x:*)`); without one, only identical values count (the caller's own check)."""
    mod = load_module(tree, spec)
    keyf = getattr(mod, "rule_key", None)
    file = host_file(spec, scope)
    if keyf is None or not file.endswith(".json"):
        return lambda rec: False
    try:
        data = _read_json(scope.host / file)
    except ValueError:
        return lambda rec: False
    node = data
    for part in spec["path"]:
        node = node.get(part) if isinstance(node, dict) else None
    keys = set()
    for decision, values in (node.items() if isinstance(node, dict) else []):
        for value in values if isinstance(values, list) else []:
            rid = _rule_id({"file": file, "path": [*spec["path"], decision], "value": value})
            if rid not in owned:
                keys.add((decision, keyf(value)))
    return lambda rec: (rec["path"][-1], keyf(rec["value"])) in keys


def host_records(tree: Path, spec: dict, scope: Scope) -> list[dict]:
    """The user's own host settings and hooks recorded in the env repo (`hosts.<adapter>` of the
    restored `local` environment), rendered by the adapter's render_host(): hook groups as
    json-list-items, settings as json-members, both owned like loome's rules and posture."""
    if scope.kind != "user":
        return []
    env = extensions.environment(scope.root)
    from . import posture as posture_mod  # noqa: PLC0415
    host = (env.get("hosts") or {}).get(Path(spec["declared_by"]).name) \
        if env.get("env") == posture_mod.LOOSEN_ENV else None
    if not host:
        return []
    mod = load_module(tree, spec)
    if mod is None or not hasattr(mod, "render_host"):
        return []
    file = host_file(spec, scope)
    out = []
    for kind, path, value in mod.render_host(host, adapter_context(scope, spec)):
        out.append({"kind": "json-list-item" if kind == "list" else "json-member", "file": file,
                    "path": list(path), "value": value, "owned": True})
    return out


PERMISSION_RECORD = "permission-rules.json"  # in the install root, next to the ledger
POSTURE_RECORD = "posture-values.json"  # the posture values this install wrote, same place
PARALLELISM_RECORD = "parallelism-values.json"  # host parallelism settings this install wrote
PARALLELISM_LEVELS = ("max", "conservative", "off")
PARALLELISM_DEFAULT = "max"


def parallelism_level(scope: Scope) -> str:
    """The install's `parallelism` setting (`max`, `conservative`, `off`; default `max`)."""
    path = scope.root / CONFIG_FILE
    if path.is_symlink():
        raise LoomeError(f"{path}: is a symlink; refusing to read parallelism")
    if not path.is_file():
        return PARALLELISM_DEFAULT
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise LoomeError(f"cannot read {path}: {exc}") from exc
    if not isinstance(cfg, dict) or cfg.get("parallelism") is None:
        return PARALLELISM_DEFAULT
    value = cfg["parallelism"]
    if value not in PARALLELISM_LEVELS:
        raise LoomeError(f"{path}: parallelism must be one of {', '.join(PARALLELISM_LEVELS)}")
    return value


def parallelism_records(tree: Path, spec: dict, scope: Scope) -> list[dict]:
    """Host settings the adapter renders from the install's `parallelism` setting."""
    if scope.kind != "user":
        return []
    level = parallelism_level(scope)
    mod = load_module(tree, spec)
    if mod is None or not hasattr(mod, "render_parallelism"):
        raise LoomeError(f"{spec['declared_by']}: parallelism-host needs a module with render_parallelism()")
    rendered = mod.render_parallelism(level, adapter_context(scope, spec))
    file = host_file(spec, scope)
    kind = "json-member" if file.endswith(".json") else "toml-key"
    return [{"kind": kind, "file": file, "path": list(path), "value": value,
             "owned": True, "record": PARALLELISM_RECORD} for path, value in rendered]


def _parallelism_found(spec: dict, scope: Scope) -> list[dict]:
    """loome's parallelism settings on disk: recorded values that still match disk."""
    file = host_file(spec, scope)
    kind = "json-member" if file.endswith(".json") else "toml-key"
    reader = _json_value if kind == "json-member" else _toml_value
    out = []
    for raw in sorted(_owned(scope, PARALLELISM_RECORD)):
        f, path, value = json.loads(raw)
        if f != file:
            continue
        if reader(scope, f, path) == json.dumps(value):
            out.append({"kind": kind, "file": f, "path": path, "value": value,
                        "owned": True, "record": PARALLELISM_RECORD})
    return out


def posture_records(tree: Path, spec: dict, scope: Scope) -> list[dict]:
    """The host settings the adapter renders from the recorded environment posture."""
    env = extensions.environment(scope.root) if scope.kind == "user" else {}
    if not env.get("env"):
        return []
    from . import posture as posture_mod  # noqa: PLC0415 - posture imports nothing of ours
    # A hand-edited record never loosens bot.
    posture = posture_mod.check(env.get("posture") or {}, env["env"])
    mod = load_module(tree, spec)
    if mod is None or not hasattr(mod, "render_posture"):
        raise LoomeError(f"{spec['declared_by']}: posture-host needs a module with render_posture()")
    loosen = env["env"] == posture_mod.LOOSEN_ENV
    ctx = dict(adapter_context(scope, spec), may_loosen=loosen,
               state_dir=str(resolve_state_root(scope)[0]))
    posture.update(posture_mod.host_posture(env, Path(spec["declared_by"]).name))
    rendered = mod.render_posture(dict(posture), env["env"], ctx)
    file = host_file(spec, scope).replace("{env}", env["env"])
    if file.endswith(".json"):
        # ("list", path, item) is a list item, owned like loome's rules; (path, value) a member.
        return [{"kind": "json-list-item", "file": file, "path": list(r[1]), "value": r[2], "owned": True}
                if len(r) == 3 else
                {"kind": "json-member", "file": file, "path": list(r[0]), "value": r[1], "owned": True}
                for r in rendered]
    if not rendered:
        return []
    top = {k: v for k, v in rendered.items() if not isinstance(v, dict)}
    text = "".join(f"{_toml_key(k)} = {_toml_scalar(v)}\n" for k, v in top.items())
    for k, v in rendered.items():
        if isinstance(v, dict):
            text += ("\n" if text else "") + toml_dump_table([k], v)
    out = [{"kind": "managed-file", "file": file,
            "content": f"{spec.get('comment', '#')} {MANAGED_HEADER}\n{text}"}]
    if spec.get("default_file") and loosen:
        # The local profile is the default on the owner's machine (用户原话 "Local profile
        # as default"): the host has no default-profile setting, so its values go into
        # the base file too, while local is the environment restored.
        base = host_file(spec, scope, spec["default_file"])
        for k, v in rendered.items():
            for path, value in ([([k, s], x) for s, x in v.items()] if isinstance(v, dict)
                                else [([k], v)]):
                out.append({"kind": "toml-key", "file": base, "path": path, "value": value,
                            "owned": True})
    return out


def _toml_value(scope: Scope, file: str, path: list) -> str | None:
    """The JSON text of the value at path in a host TOML file, or None."""
    try:
        node = toml_load(scope.host / file)
    except ValueError:
        return None
    for part in path:
        node = node.get(part) if isinstance(node, dict) else None
    return None if node is None else json.dumps(node)


def _json_value(scope: Scope, file: str, path: list) -> str | None:
    """The JSON text of the value at path in a host .json file, or None."""
    try:
        node = _read_json(scope.host / file)
    except ValueError:
        return None
    for part in path:
        node = node.get(part) if isinstance(node, dict) else None
    return None if node is None else json.dumps(node)


def _posture_found(spec: dict, scope: Scope) -> list[dict]:
    """loome's posture settings on disk: recorded json values that still hold
    the value loome wrote, or generated per-environment files."""
    file = host_file(spec, scope)
    out = []
    if spec.get("default_file"):
        base = host_file(spec, scope, spec["default_file"])
        for raw in sorted(_owned(scope, POSTURE_RECORD)):
            f, path, value = json.loads(raw)
            if f == base and _toml_value(scope, f, path) == json.dumps(value):
                out.append({"kind": "toml-key", "file": f, "path": path, "value": value,
                            "owned": True})
    if file.endswith(".json"):
        for raw in sorted(_owned(scope, POSTURE_RECORD)):
            f, path, value = json.loads(raw)
            if f != file:
                continue
            if _json_value(scope, f, path) == json.dumps(value):
                out.append({"kind": "json-member", "file": f, "path": path, "value": value,
                            "owned": True})
        return out
    pattern = Path(file.replace("{env}", "*"))
    base = scope.host / pattern.parent
    if not base.is_dir():
        return out
    for entry in sorted(base.glob(pattern.name)):
        if entry.is_file() and not entry.is_symlink():
            text = entry.read_text(encoding="utf-8")
            if text.split("\n", 1)[0].endswith(MANAGED_HEADER):
                out.append({"kind": "managed-file", "file": str(pattern.parent / entry.name),
                            "content": text})
    return out


def _rule_id(rec: dict) -> str:
    return json.dumps([rec["file"], list(rec["path"]), rec["value"]], sort_keys=True)


def _owned(scope: Scope, name: str = PERMISSION_RECORD) -> set:
    """The rules (or posture values) this install wrote into host files (by _rule_id)."""
    try:
        data = json.loads((scope.root / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    rules = data.get("rules") if isinstance(data, dict) else None
    return {json.dumps(r, sort_keys=True) for r in rules or [] if isinstance(r, list) and len(r) == 3}


def _set_owned(scope: Scope, rec: dict, owned: bool, name: str = PERMISSION_RECORD) -> None:
    rules = _owned(scope, name)
    rules.add(_rule_id(rec)) if owned else rules.discard(_rule_id(rec))
    path = scope.root / name
    if not rules:
        if path.is_file():
            path.unlink()
        return
    if not scope.root.is_dir():
        return
    write_atomic(path, dump_json({"rules": [json.loads(r) for r in sorted(rules)]}))


def _on_disk(scope: Scope, rec: dict) -> bool:
    try:
        lst = _json_list(_read_json(scope.host / rec["file"]), rec["path"], create=False)
    except ValueError:
        return False
    return rec["value"] in (lst or [])


def _permission_found(spec: dict, scope: Scope) -> list[dict]:
    """loome's rules in a permissions-host .json file: recorded ones still on disk,
    plus the legacy values an older loome wrote before the record existed."""
    file = host_file(spec, scope)
    out = []
    for raw in sorted(_owned(scope)):
        f, path, value = json.loads(raw)
        rec = {"kind": "json-list-item", "file": f, "path": path, "value": value, "owned": True}
        if f == file and _on_disk(scope, rec):
            out.append(rec)
    out += [r for r in _legacy_records(spec, scope) if _on_disk(scope, r)]
    if _record_lost(scope) and spec.get("tree"):
        try:
            out += [r for r in permission_records(Path(spec["tree"]), spec, scope)
                    if r["kind"] == "json-list-item" and _on_disk(scope, r)]
        except LoomeError:
            pass  # a broken policy must not block uninstall
    return out


def _record_lost(scope: Scope) -> bool:
    """The ledger says this install keeps a record of its rules, but the record is
    gone (deleted by hand). Rules matching the current policy are then taken back
    as loome's, or they would stay forever; a user's identical rule is claimed
    too. An install from before the record has no such ledger flag: only the
    `legacy_values` an older loome wrote are claimed there."""
    try:
        led = ledger.load(scope)
    except LoomeError:
        return False
    return bool(led and led.get("permission_record")) and \
        not (scope.root / PERMISSION_RECORD).is_file()


def _legacy_records(spec: dict, scope: Scope) -> list[dict]:
    """Rules an older loome wrote by value, before the record existed (`legacy_values`)."""
    if not host_file(spec, scope).endswith(".json"):
        return []
    return [{"kind": "json-list-item", "file": host_file(spec, scope),
             "path": [*spec["path"], list_key], "value": _expand_value(value, scope), "owned": True}
            for list_key, values in (spec.get("legacy_values") or {}).items() for value in values]


def _managed_content(spec: dict, scope: Scope) -> str:
    comment = spec.get("comment", "#")
    lines = [f"{comment} {MANAGED_HEADER}"] + [_expand_value(x, scope) for x in spec["lines"]]
    return "\n".join(lines) + "\n"


def agents_md_enabled(scope: Scope) -> bool:
    """Whether the install's config asks for the AGENTS.md block.

    No config file yet means a first install, which gets the template's value
    (on) in the same run; an existing file without the key stays off, so no
    installed config changes meaning.
    """
    path = scope.root / CONFIG_FILE
    if not path.is_file():
        return True
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise LoomeError(f"cannot read {path}: {exc}") from exc
    value = cfg.get("agents_md", False) if isinstance(cfg, dict) else False
    if not isinstance(value, bool):
        raise LoomeError(f"{path}: agents_md must be true or false")
    return value


def block_content(scope: Scope) -> str:
    router = ROUTER.replace("{loome}", scope.ref)
    return f"{BLOCK_BEGIN}\n{BLOCK_TEXT.format(router=router)}\n{BLOCK_END}\n"


def _agents_md_record(spec: dict, scope: Scope) -> dict | None:
    """The block a rules file should hold, or None when it gets none.

    "only_if_exists": the file is written only when it already exists as a
    regular file (a repo's CLAUDE.md, which loome never creates).
    "skip_if_contains": no block when the file already contains this text
    (a CLAUDE.md that imports AGENTS.md gets the block from there).
    """
    if not agents_md_enabled(scope):
        return None
    file = host_file(spec, scope)
    path = scope.host / file
    if spec.get("only_if_exists") and (path.is_symlink() or not path.is_file()):
        return None
    skip = spec.get("skip_if_contains")
    if skip and path.is_file():
        try:
            if skip in _read_rules(path):
                return None
        except UnicodeDecodeError:
            pass  # blocker() reports it

    return {"kind": "agents-md", "file": file, "content": block_content(scope)}


def key(rec: dict) -> tuple:
    return tuple(sorted((k, json.dumps(v, sort_keys=True)) for k, v in rec.items()))


# --- discovery --------------------------------------------------------------


def discover(scope: Scope, trees: list[Path]) -> list[dict]:
    """Pointers on disk that belong to this install, found without a ledger."""
    specs = [s for t in trees for s in load_specs(t, scope)]
    found = []
    seen = set()

    def add(rec):
        k = key(rec)
        if k not in seen:
            seen.add(k)
            found.append(rec)

    for d in sorted({host_file(s, scope, s["dir"]).rstrip("/")
                     for s in specs if s.get("kind") == "skill-links"}):
        base = scope.host / d
        if not base.is_dir() or base.is_symlink():
            continue
        for entry in sorted(base.iterdir()):
            if entry.is_symlink() and _inside(scope.root, entry.parent, os.readlink(entry)):
                add({"kind": "symlink", "path": f"{d}/{entry.name}",
                     "target": os.readlink(entry)})

    json_values: dict[tuple, set] = {}
    by_command: set[tuple] = set()
    for s in specs:
        if s.get("kind") == "json-list-item":
            loc = (host_file(s, scope), tuple(s["path"]))
            json_values.setdefault(loc, set()).add(
                json.dumps(_expand_value(s["value"], scope), sort_keys=True))
            if s.get("match", "value") == "command":
                by_command.add(loc)
            elif s.get("match", "value") != "value":
                raise LoomeError(f"{s['declared_by']}: unknown match {s['match']!r}")
        elif s.get("kind") == "permissions-host" and host_file(s, scope).endswith(".json"):
            for rec in _permission_found(s, scope):
                add(rec)
        elif s.get("kind") == "posture-host" and scope.kind == "user":
            for rec in _posture_found(s, scope):
                add(rec)
        elif s.get("kind") == "parallelism-host" and scope.kind == "user":
            for rec in _parallelism_found(s, scope):
                add(rec)
        elif s.get("kind") == "hook-host":
            # Hook entries are recognised by command path, under every mapped event.
            hooks_file = host_file(s, scope)
            for event in s["events"].values():
                loc = (hooks_file, (*s["path"], event))
                json_values.setdefault(loc, set())
                by_command.add(loc)
            expected = (scope.host / hooks_file).resolve()
            for link_path, _ in _hook_link_specs(Path(s["tree"]), s, scope):
                cur = scope.host
                symlink_ancestor = False
                for part in Path(link_path).parts[:-1]:
                    cur = cur / part
                    if cur.is_symlink():
                        symlink_ancestor = True
                        break
                if symlink_ancestor:
                    continue
                entry = scope.host / link_path
                if entry.is_symlink():
                    raw = os.readlink(entry)
                    if _same_target(expected, entry.parent, raw):
                        add({"kind": "symlink", "path": link_path, "target": raw, "keep_dir": True})
    pattern = _command_pattern(scope, specs)
    for (file, path), values in sorted(json_values.items()):
        try:
            lst = _json_list(_read_json(scope.host / file), list(path), create=False)
        except ValueError:
            continue
        for item in lst or []:
            if json.dumps(item, sort_keys=True) in values or (
                (file, path) in by_command and any(pattern.search(c) for c in _commands(item))
            ):
                add({"kind": "json-list-item", "file": file, "path": list(path), "value": item})

    git_values: dict[str, set] = {}
    for s in specs:
        if s.get("kind") == "git-config":
            git_values.setdefault(s["key"], set()).add(_expand_value(s["value"], scope))
    for k, values in sorted(git_values.items()):
        current = git_config_get(scope.host, k)
        if current in values:
            add({"kind": "git-config", "key": k, "value": current})

    # MCP tables: only the adapter can tell its launcher from a path that
    # merely mentions the install root, so it decides.
    for rec in _connector_records(scope, specs):
        add(rec)

    # Hook trust records, keyed by hooks file, event and position. loome
    # claims the record of a position that holds a loome entry, of a user
    # entry that install will move (the record is rewritten at its new key),
    # and of a position that holds nothing. Records of user entries that
    # stay where they are are never touched.
    for s in specs:
        if s.get("kind") != "hook-trust":
            continue
        host, mod, hooks_file, config, state = _trust_context(s, specs, scope)
        if state is None:
            continue
        doc = _hooks_doc(scope, host)
        for state_key, value in sorted(state.items() if isinstance(state, dict) else []):
            parsed = mod.parse_trust_key(state_key, hooks_file)
            if parsed is None or parsed[0] not in host["events"].values():
                continue
            event, group_index, _h = parsed
            lst, ours, moved = _trust_layout(doc, host, event, pattern)
            # A record past the end is a leftover of a loome entry only while
            # loome still has entries there; otherwise it is not ours to judge.
            if ((group_index >= len(lst) and ours) or group_index in ours
                    or moved.get(group_index, group_index) != group_index):
                add({"kind": "toml-table", "file": config,
                     "path": ["hooks", "state", state_key], "value": value})

    for file in sorted({host_file(s, scope) for s in specs if s.get("kind") == "managed-file"
                        or (s.get("kind") == "permissions-host"
                            and not host_file(s, scope).endswith(".json"))}):
        path = scope.host / file
        if path.is_file() and not path.is_symlink():
            text = path.read_text(encoding="utf-8")
            first = text.split("\n", 1)[0]
            if first.endswith(MANAGED_HEADER):
                add({"kind": "managed-file", "file": file, "content": text})

    for file in sorted({host_file(s, scope) for s in specs if s.get("kind") == "agents-md"}):
        path = scope.host / file
        if not path.is_file() or path.is_symlink():
            continue
        try:
            blocks = [_normal_block(m.group(0)) for m in BLOCK_RE.finditer(_read_rules(path))]
        except UnicodeDecodeError:
            continue  # not UTF-8: loome never wrote a block there
        for block in dict.fromkeys(blocks):
            rec = {"kind": "agents-md", "file": file, "content": block}
            if blocks.count(block) > 1:
                rec["copies"] = blocks.count(block)  # never desired, so reported and rewritten
            add(rec)

    if scope.kind == "repo" and _has_ignore_block(scope.host / ".gitignore"):
        add({"kind": "gitignore-line", "file": ".gitignore", "line": LOCAL_IGNORE_LINE})
    return found


def connector_records(scope: Scope, trees: list[Path]) -> list[dict]:
    """loome's rendered connectors on disk (TOML tables and JSON members)."""
    out, seen = [], set()
    for rec in _connector_records(scope, [s for t in trees for s in load_specs(t, scope)]):
        if key(rec) not in seen:
            seen.add(key(rec))
            out.append(rec)
    return out


def connector_files(tree: Path, scope: Scope) -> list[str]:
    """Host files the mcp-host specs of tree write in scope (e.g. a clone's generated files)."""
    return sorted({host_file(s, scope) for s in load_specs(tree, scope) if s.get("kind") == "mcp-host"})


def dir_env_vars(tree: Path, scope: Scope) -> list[str]:
    """Environment variables that relocate host files (the specs' dir_env)."""
    return sorted({v for s in load_specs(tree, scope) for v in (s.get("dir_env") or {})})


def connector_desired(tree: Path, scope: Scope, servers: dict) -> list[dict]:
    """The connector records every mcp-host of tree renders for servers in scope."""
    return [rec for spec in load_specs(tree, scope) if spec.get("kind") == "mcp-host"
            for rec in _mcp_records(tree, spec, scope, servers)]


def _connector_records(scope: Scope, specs: list[dict]) -> list[dict]:
    out = []
    for s in specs:
        if s.get("kind") != "mcp-host":
            continue
        file, table = host_file(s, scope), s["table"]
        mod = load_module(Path(s["tree"]), s)
        if mod is None or not hasattr(mod, "owns_mcp"):
            continue
        is_json = file.endswith(".json")
        try:
            data = _read_json(scope.host / file) if is_json else toml_load(scope.host / file)
        except ValueError:
            continue
        group = data.get(table)
        ctx = adapter_context(scope, s)
        for name, value in sorted(group.items() if isinstance(group, dict) else []):
            if isinstance(value, dict) and mod.owns_mcp(value, ctx):
                out.append({"kind": "json-member" if is_json else "toml-table", "file": file,
                            "path": [table, name], "value": value})
    return out


def _inside(root: Path, link_dir: Path, target: str) -> bool:
    resolved = Path(os.path.normpath(link_dir / target))
    return resolved == root or root in resolved.parents


def _same_target(expected: Path, link_dir: Path, raw_target: str) -> bool:
    """True when `raw_target` resolves to `expected` without requiring the target to exist."""
    resolved = Path(os.path.normpath(link_dir / raw_target))
    if resolved == expected:
        return True
    try:
        return resolved.resolve() == expected.resolve()
    except (OSError, RuntimeError):
        return False


def _has_ignore_block(path: Path) -> bool:
    if not path.is_file():
        return False
    lines = path.read_text(encoding="utf-8").splitlines()
    return any(a == MARKER and b == LOCAL_IGNORE_LINE for a, b in zip(lines, lines[1:]))


# --- planning ---------------------------------------------------------------


def freed_slots(removes: list[dict]) -> set:
    """Locations that will be free once `removes` are applied."""
    out = set()
    for r in removes:
        if r["kind"] == "symlink":
            out.add(("symlink", r["path"]))
        elif r["kind"] == "git-config":
            out.add(("git-config", r["key"]))
        elif r["kind"] in ("toml-table", "json-member"):
            out.add((r["kind"], r["file"], tuple(r["path"])))
        elif r["kind"] == "managed-file":
            out.add(("managed-file", r["file"]))
        elif r["kind"] == "toml-key":
            out.add(("toml-key", r["file"], tuple(r["path"])))
        elif r["kind"] == "agents-md":
            out.add(("agents-md", r["file"]))
    return out


def blocker(scope: Scope, rec: dict, freed: set) -> str | None:
    """Why rec cannot be written, or None."""
    host = scope.host
    kind = rec["kind"]
    if kind == "symlink":
        cur = host
        for part in Path(rec["path"]).parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                return f"{rec['path']}: parent {cur.relative_to(host)} is a symlink"
            if cur.exists() and not cur.is_dir():
                return f"{rec['path']}: parent {cur.relative_to(host)} is not a directory"
        path = host / rec["path"]
        if (path.is_symlink() or path.exists()) and ("symlink", rec["path"]) not in freed:
            what = f"symlink to {os.readlink(path)}" if path.is_symlink() else "a file or directory"
            return f"{rec['path']}: already exists ({what})"
        return None
    if kind == "json-list-item":
        try:
            _json_list(_read_json(host / rec["file"]), rec["path"], create=False)
        except ValueError as exc:
            return f"{rec['file']}: {exc}"
        return None
    if kind == "toml-table":
        try:
            data = toml_load(host / rec["file"])
        except ValueError as exc:
            return f"{rec['file']}: {exc}"
        node = data
        for depth, part in enumerate(rec["path"]):
            node = node.get(part)
            if node is None:
                break
            if not isinstance(node, dict):
                where = ".".join(rec["path"][: depth + 1])
                return f"{rec['file']}: {where} is not a table ({type(node).__name__})"
        if node is not None and ("toml-table", rec["file"], tuple(rec["path"])) not in freed:
            return f"{rec['file']}: [{'.'.join(rec['path'])}] already exists (not loome's)"
        return None
    if kind == "json-member":
        try:
            node = _read_json(host / rec["file"])
        except ValueError as exc:
            return f"{rec['file']}: {exc}"
        for depth, part in enumerate(rec["path"]):
            node = node.get(part)
            if node is None:
                break
            if not isinstance(node, dict) and depth < len(rec["path"]) - 1:
                where = ".".join(rec["path"][: depth + 1])
                return f"{rec['file']}: {where} is not an object ({type(node).__name__})"
        if node is not None and ("json-member", rec["file"], tuple(rec["path"])) not in freed:
            return f"{rec['file']}: {'.'.join(rec['path'])} already exists (not loome's)"
        return None
    if kind == "toml-key":
        try:
            data = toml_load(host / rec["file"])
        except ValueError as exc:
            return f"{rec['file']}: {exc}"
        node = data
        for depth, part in enumerate(rec["path"][:-1]):
            node = node.get(part)
            if node is None:
                break
            if not isinstance(node, dict):
                return f"{rec['file']}: {'.'.join(rec['path'][:depth + 1])} is not a table"
        here = node.get(rec["path"][-1]) if isinstance(node, dict) else None
        if here is not None and ("toml-key", rec["file"], tuple(rec["path"])) not in freed:
            where = "your loome config" if rec.get("record") == PARALLELISM_RECORD else "your env repo's posture"
            return (f"{rec['file']}: {'.'.join(rec['path'])} is already set to {json.dumps(here)} "
                    f"(not loome's; remove it or put it in {where})")
        return None
    if kind == "managed-file":
        path = host / rec["file"]
        if (path.is_symlink() or path.exists()) and ("managed-file", rec["file"]) not in freed:
            return f"{rec['file']}: already exists (not generated by loome)"
        return None
    if kind == "agents-md":
        path = host / rec["file"]
        if path.is_symlink():
            return f"{rec['file']}: is a symlink; loome does not write through it"
        if path.exists() and not path.is_file():
            return f"{rec['file']}: exists and is not a regular file"
        if path.is_file():
            try:
                text = _read_rules(path)
            except UnicodeDecodeError:
                return f"{rec['file']}: is not UTF-8; loome does not edit it"
            if MARKER_RE.search(BLOCK_RE.sub("", text)):
                return f"{rec['file']}: has an unmatched {BLOCK_BEGIN} or {BLOCK_END} marker"
        return None
    if kind == "git-config":
        current = git_config_get(host, rec["key"])
        if current is not None and ("git-config", rec["key"]) not in freed:
            return f"git config {rec['key']} is already {current!r}"
        if rec["key"] == "core.hooksPath" and current is None:
            existing = _active_default_hooks(host)
            if existing:
                return ("core.hooksPath would disable existing hooks in .git/hooks: "
                        + ", ".join(existing))
        return None
    return None


# --- applying ---------------------------------------------------------------


def apply(scope: Scope, rec: dict) -> None:
    host = scope.host
    kind = rec["kind"]
    if kind == "symlink":
        path = host / rec["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(rec["target"], path)
    elif kind == "json-list-item":
        file = host / rec["file"]
        data = _read_json(file)
        _json_list(data, rec["path"], create=True).append(rec["value"])
        mode = _mode(file) or (0o600 if scope.kind == "user" else None)
        write_atomic(file, dump_json(data), mode=mode)
        if rec.get("owned"):
            _set_owned(scope, rec, True)
    elif kind == "git-config":
        git(host, "config", "--local", rec["key"], rec["value"])
    elif kind == "toml-table":
        file = host / rec["file"]
        text = toml_append_table(_read_text(file), rec["path"], rec["value"])
        write_atomic(file, text.encode("utf-8"), mode=_mode(file))
    elif kind == "json-member":
        file = host / rec["file"]
        data = _read_json(file)
        node = data
        for part in rec["path"][:-1]:
            node = node.setdefault(part, {})
        node[rec["path"][-1]] = rec["value"]
        # A user-scope host file may later hold the host's login state: create it private.
        mode = _mode(file) or (0o600 if scope.kind == "user" else None)
        write_atomic(file, dump_json(data), mode=mode)
        if rec.get("owned"):
            _set_owned(scope, rec, True, rec.get("record", POSTURE_RECORD))
    elif kind == "toml-key":
        file = host / rec["file"]
        write_atomic(file, toml_set_key(_read_text(file), rec["path"], rec["value"]).encode("utf-8"),
                     mode=_mode(file) or 0o600)
        if rec.get("owned"):
            _set_owned(scope, rec, True, rec.get("record", POSTURE_RECORD))
    elif kind == "managed-file":
        write_atomic(host / rec["file"], rec["content"].encode("utf-8"))
    elif kind == "agents-md":
        file = host / rec["file"]
        text = _read_rules(file) if file.exists() else ""
        eol = "\r\n" if "\r\n" in text else "\n"
        if text and not text.endswith("\n"):
            text += eol
        if text:
            text += eol
        write_atomic(file, (text + rec["content"].replace("\n", eol)).encode("utf-8"))
    elif kind == "gitignore-line":
        file = host / rec["file"]
        text = file.read_text(encoding="utf-8") if file.exists() else ""
        if text and not text.endswith("\n"):
            text += "\n"
        if text:
            text += "\n"
        text += f"{MARKER}\n{rec['line']}\n"
        write_atomic(file, text.encode("utf-8"))


def remove(scope: Scope, rec: dict) -> None:
    host = scope.host
    kind = rec["kind"]
    if kind == "symlink":
        path = host / rec["path"]
        if path.is_symlink():
            path.unlink()
            if not rec.get("keep_dir"):
                rmdir_empty(path.parent, host)
    elif kind == "json-list-item":
        file = host / rec["file"]
        data = _read_json(file)
        lst = _json_list(data, rec["path"], create=False)
        if lst is not None:
            lst[:] = [v for v in lst if v != rec["value"]]
            _prune_empty(data, rec["path"])
            if data:
                write_atomic(file, dump_json(data), mode=_mode(file))
            else:
                file.unlink()
                rmdir_empty(file.parent, host)
        if rec.get("owned"):
            _set_owned(scope, rec, False)
    elif kind == "git-config":
        git(host, "config", "--local", "--unset", rec["key"], check=False)
    elif kind == "toml-table":
        file = host / rec["file"]
        if file.is_file():
            text = toml_remove_table(_read_text(file), rec["path"])
            if text.strip():
                write_atomic(file, text.encode("utf-8"), mode=_mode(file))
            else:
                file.unlink()
                rmdir_empty(file.parent, host)
    elif kind == "json-member":
        file = host / rec["file"]
        data = _read_json(file)
        node = data
        for part in rec["path"][:-1]:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, dict) and rec["path"][-1] in node:
            del node[rec["path"][-1]]
            _prune_empty(data, rec["path"][:-1])
            if data:
                write_atomic(file, dump_json(data), mode=_mode(file))
            else:
                file.unlink()
                rmdir_empty(file.parent, host)
        if rec.get("owned"):
            _set_owned(scope, rec, False, rec.get("record", POSTURE_RECORD))
    elif kind == "toml-key":
        file = host / rec["file"]
        if file.is_file():
            text = toml_remove_key(_read_text(file), rec["path"])
            if text.strip():
                write_atomic(file, text.encode("utf-8"), mode=_mode(file))
            else:
                file.unlink()
                rmdir_empty(file.parent, host)
        if rec.get("owned"):
            _set_owned(scope, rec, False, rec.get("record", POSTURE_RECORD))
    elif kind == "managed-file":
        file = host / rec["file"]
        if file.is_file():
            file.unlink()
            rmdir_empty(file.parent, host)
    elif kind == "agents-md":
        file = host / rec["file"]
        if file.is_file() and not file.is_symlink():
            text = _strip_blocks(_read_rules(file), rec["content"])
            if text.strip():
                write_atomic(file, text.encode("utf-8"))
            else:
                file.unlink()
                rmdir_empty(file.parent, host)
    elif kind == "gitignore-line":
        file = host / rec["file"]
        lines = file.read_text(encoding="utf-8").splitlines()
        out, i = [], 0
        while i < len(lines):
            if lines[i] == MARKER and i + 1 < len(lines) and lines[i + 1] == rec["line"]:
                i += 2
                continue
            out.append(lines[i])
            i += 1
        while out and out[-1] == "":
            out.pop()
        write_atomic(file, ("\n".join(out) + "\n" if out else "").encode("utf-8"))


def describe(rec: dict) -> str:
    kind = rec["kind"]
    if kind == "symlink":
        return f"symlink {rec['path']} -> {rec['target']}"
    if kind == "json-list-item":
        shown = rec["value"] if isinstance(rec["value"], str) else json.dumps(rec["value"])
        if len(shown) > 80:
            shown = shown[:77] + "..."
        return f"{rec['file']} {'.'.join(rec['path'])} item {shown!r}"
    if kind == "git-config":
        return f"git config {rec['key']}={rec['value']}"
    if kind == "gitignore-line":
        return f"{rec['file']}: {MARKER} / {rec['line']}"
    if kind == "toml-table":
        return f"{rec['file']} [{'.'.join(rec['path'])}]"
    if kind == "json-member":
        return f"{rec['file']} {'.'.join(rec['path'])}"
    if kind == "managed-file":
        return f"{rec['file']} (generated file)"
    if kind == "toml-key":
        return f"{rec['file']} {'.'.join(rec['path'])} = {json.dumps(rec['value'])}"
    if kind == "agents-md":
        return f"{rec['file']}: {BLOCK_BEGIN} block"
    return kind


def _read_rules(path: Path) -> str:
    """A rules file's text with its line endings kept (CRLF stays CRLF)."""
    with open(path, encoding="utf-8", newline="") as fh:
        return fh.read()


def _normal_block(block: str) -> str:
    block = block.replace("\r\n", "\n")
    return block if block.endswith("\n") else block + "\n"


def _strip_blocks(text: str, content: str) -> str:
    """Text without the blocks equal to content, also dropping the blank line
    apply() put before each. Other blocks (a current one next to a stale one)
    stay where they are."""
    out, pos = [], 0
    for m in BLOCK_RE.finditer(text):
        if _normal_block(m.group(0)) != content:
            continue
        before = text[pos:m.start()]
        for eol in ("\r\n", "\n"):
            if before.endswith(eol + eol):
                before = before[:-len(eol)]
                break
        out.append(before)
        pos = m.end()
    out.append(text[pos:])
    return "".join(out)


def unremovable(scope: Scope, rec: dict) -> str | None:
    """Why removing rec would not take effect (checked before anything is written)."""
    if rec["kind"] == "toml-key":
        try:
            data = tomllib.loads(toml_remove_key(_read_text(scope.host / rec["file"]), rec["path"]))
        except (OSError, ValueError) as exc:
            return f"{rec['file']}: removing {'.'.join(rec['path'])} leaves invalid TOML ({exc})"
        node = data
        for part in rec["path"]:
            node = node.get(part) if isinstance(node, dict) else None
        return (f"{rec['file']}: {'.'.join(rec['path'])} is not on one line loome can remove; "
                "remove it by hand") if node is not None else None
    if rec["kind"] != "toml-table":
        return None
    path = scope.host / rec["file"]
    try:
        data = tomllib.loads(toml_remove_table(_read_text(path), rec["path"]))
    except (OSError, ValueError) as exc:
        return f"{rec['file']}: removing [{'.'.join(rec['path'])}] leaves invalid TOML ({exc})"
    node = data
    for part in rec["path"]:
        node = node.get(part) if isinstance(node, dict) else None
    if node is not None:
        return (f"{rec['file']}: [{'.'.join(rec['path'])}] is not written as its own table "
                "section; remove it by hand")
    return None


def toml_result_problems(scope: Scope, removes: list[dict], writes: list[dict]) -> list:
    """Simulate every TOML change per file and check the result still parses."""
    out = []
    kinds = ("toml-table", "toml-key")
    files = sorted({r["file"] for r in removes + writes if r["kind"] in kinds})
    for file in files:
        try:
            text = _read_text(scope.host / file)
            for r in removes:
                if r["kind"] == "toml-table" and r["file"] == file:
                    text = toml_remove_table(text, r["path"])
                elif r["kind"] == "toml-key" and r["file"] == file:
                    text = toml_remove_key(text, r["path"])
            for r in writes:
                if r["kind"] == "toml-table" and r["file"] == file:
                    text = toml_append_table(text, r["path"], r["value"])
                elif r["kind"] == "toml-key" and r["file"] == file:
                    text = toml_set_key(text, r["path"], r["value"])
            tomllib.loads(text)
        except (OSError, ValueError) as exc:
            out.append((file, f"{file}: the result would not be valid TOML ({exc}); "
                              "nothing in it was changed"))
    return out


def extra_keys(have, want, prefix="") -> list[str]:
    """Dotted keys present in have but not in want (recursing into tables)."""
    out = []
    if isinstance(have, dict) and isinstance(want, dict):
        for k, v in have.items():
            if k not in want:
                out.append(prefix + k)
            else:
                out += extra_keys(v, want[k], prefix + k + ".")
    return out


def problem(scope: Scope, rec: dict) -> str | None:
    """A present pointer that is broken (dangling symlink)."""
    if rec["kind"] == "symlink" and not (scope.host / rec["path"]).exists():
        return f"{rec['path']}: dangling symlink -> {rec['target']}"
    return None


# --- helpers ----------------------------------------------------------------


def _read_json(path: Path):
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except ValueError as exc:
        raise ValueError(f"invalid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError("top level is not an object")
    return data


def _mode(path: Path) -> int | None:
    """Keep a host file's permissions (e.g. a 0600 ~/.claude.json) when rewriting it."""
    try:
        return path.stat().st_mode & 0o777
    except OSError:
        return None


def _json_list(data: dict, path: list, create: bool):
    node = data
    for i, part in enumerate(path):
        last = i == len(path) - 1
        if part not in node:
            if not create:
                return None
            node[part] = [] if last else {}
        node = node[part]
        if last and not isinstance(node, list):
            raise ValueError(f"{'.'.join(path)} is not a list")
        if not last and not isinstance(node, dict):
            raise ValueError(f"{'.'.join(path[: i + 1])} is not an object")
    return node


def _prune_empty(data: dict, path: list) -> None:
    # Drop containers left empty by a removal, deepest first.
    for depth in range(len(path), 0, -1):
        parent = data
        for part in path[: depth - 1]:
            parent = parent.get(part, {})
        name = path[depth - 1]
        if name in parent and parent[name] in ([], {}):
            del parent[name]
        else:
            break


def list_tail_matches(scope: Scope, file: str, path: list, values: list) -> bool:
    """True when the JSON list at `file`/`path` already ends with `values` in exact order
    and contains none of `values` earlier in the list."""
    if not values:
        return False
    try:
        lst = _json_list(_read_json(scope.host / file), list(path), create=False)
    except (OSError, ValueError):
        return False
    if not lst or len(lst) < len(values):
        return False
    n = len(values)
    want_json = [json.dumps(v, sort_keys=True) for v in values]
    tail_json = [json.dumps(v, sort_keys=True) for v in lst[-n:]]
    if tail_json != want_json:
        return False
    want_set = set(want_json)
    return not any(json.dumps(v, sort_keys=True) in want_set for v in lst[:-n])


def git_config_get(repo: Path, key_: str) -> str | None:
    proc = git(repo, "-c", "core.fsmonitor=false", "config", "--local", "--get", key_, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def _active_default_hooks(repo: Path) -> list[str]:
    proc = git(repo, "-c", "core.fsmonitor=false", "rev-parse", "--git-path", "hooks", check=False)
    if proc.returncode != 0:
        return []
    hooks = Path(proc.stdout.strip())
    if not hooks.is_absolute():
        hooks = repo / hooks
    if not hooks.is_dir():
        return []
    return sorted(p.name for p in hooks.iterdir() if p.is_file() and not p.name.endswith(".sample"))


# --- TOML -------------------------------------------------------------------
# Only what loome writes: tables of strings, numbers, booleans, string arrays
# and sub-tables. Reading uses tomllib; writing and removal work on the text,
# so the user's own content and comments outside loome's tables are kept and
# the file's newline style is preserved.

_BARE = re.compile(r"^[A-Za-z0-9_-]+$")
_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\t": "\\t", "\n": "\\n",
            "\f": "\\f", "\r": "\\r"}
_TRIPLES = ("'" * 3, '"' * 3)


def _read_text(path: Path) -> str:
    # newline="" keeps \r\n as it is on disk.
    if not path.exists():
        return ""
    with open(path, encoding="utf-8", newline="") as fh:
        return fh.read()


def toml_load(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(_read_text(path))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid TOML ({exc})") from exc


def _toml_string(v: str) -> str:
    """A TOML basic string; non-ASCII stays raw UTF-8 (no surrogate escapes)."""
    out = []
    for ch in v:
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_key(k: str) -> str:
    return k if _BARE.match(k) else _toml_string(k)


def _toml_scalar(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return _toml_string(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_scalar(x) for x in v) + "]"
    raise ValueError(f"cannot write {type(v).__name__} to TOML")


def toml_dump_table(path: list, value: dict) -> str:
    """[a.b] with scalar keys first, then each sub-table as its own section."""
    lines = ["[" + ".".join(_toml_key(p) for p in path) + "]"]
    subs = []
    for k, v in value.items():
        if isinstance(v, dict):
            subs.append((k, v))
        else:
            lines.append(f"{_toml_key(k)} = {_toml_scalar(v)}")
    out = "\n".join(lines) + "\n"
    for k, v in subs:
        out += "\n" + toml_dump_table([*path, k], v)
    return out


def _newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def toml_append_table(text: str, path: list, value: dict) -> str:
    nl = _newline(text)
    body = text.rstrip()
    block = toml_dump_table(path, value).replace("\n", nl)
    return (body + nl + nl if body else "") + block


def _skip_string(line: str, i: int) -> int:
    """Index just past the single-line string starting at line[i]."""
    quote, j = line[i], i + 1
    while j < len(line) and line[j] != quote:
        j += 2 if (quote == '"' and line[j] == "\\") else 1
    return j + 1


def _advance(line: str, state, depth: int, value_only: bool):
    """Track multi-line strings and array depth across one line.

    state is the open triple quote or None; depth counts open array brackets.
    On a key = value line (value_only) only the part after '=' is a value.
    """
    i = 0
    if value_only:
        i = 0
        while i < len(line) and line[i] not in "=#":
            i = _skip_string(line, i) if line[i] in "\"'" else i + 1
        if i >= len(line) or line[i] == "#":
            return state, depth
        i += 1
    while i < len(line):
        if state is not None:
            if state == '"' * 3 and line[i] == "\\":
                i += 2  # an escape, e.g. \" inside a multi-line basic string
            elif line.startswith(state, i):
                i, state = i + 3, None
            else:
                i += 1
            continue
        c = line[i]
        if c == "#":
            break
        if line.startswith(_TRIPLES, i):
            state, i = line[i:i + 3], i + 3
        elif c in "\"'":
            i = _skip_string(line, i)
        else:
            if c == "[":
                depth += 1
            elif c == "]":
                depth = max(depth - 1, 0)
            i += 1
    return state, depth


def _scan(text: str):
    """Yield (line, header path or None). Lines inside multi-line strings and
    multi-line arrays are data, never headers."""
    state, depth = None, 0
    for line in text.splitlines(keepends=True):
        top = state is None and depth == 0
        header = _header_path(line) if top else None
        if header is None:
            state, depth = _advance(line, state, depth, value_only=top)
        yield line, header


def _header_path(line: str) -> list | None:
    """The key path of a [table] or [[array]] header line, or None.

    Raises ValueError for a header loome cannot read (removal is then refused).
    """
    m = re.match(r"^\s*\[\[?(.*?)\]\]?\s*(#.*)?$", line.rstrip("\r\n"))
    if not m:
        return None
    parts, cur, i, raw = [], "", 0, m.group(1).strip()
    try:
        while i < len(raw):
            c = raw[i]
            if c in "\"'":
                end = _skip_string(raw, i)
                if end > len(raw):
                    raise ValueError("unterminated quoted key")
                cur += tomllib.loads("k = " + raw[i:end])["k"]
                i = end
            elif c == ".":
                parts.append(cur.strip())
                cur, i = "", i + 1
            else:
                cur += c
                i += 1
    except (IndexError, ValueError) as exc:
        raise ValueError(f"cannot read table header {line.strip()!r}") from exc
    parts.append(cur.strip())
    return parts


def _is_trivia(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _key_line(line: str, key: str) -> bool:
    """A one-line `key = value` assignment of exactly this (bare or quoted) key."""
    return re.match(rf"^\s*(?:{re.escape(key)}|\"{re.escape(key)}\")\s*=", line) is not None


def toml_set_key(text: str, path: list, value) -> str:
    """Set a top-level key (path [k]) or a key of a top-level table (path [t, k]) on
    one line: under the table's header when it has one, else as a dotted key before
    the first header. The key must not be set yet (blocker() checks)."""
    nl = _newline(text)
    if len(path) == 2:
        lines = list(_scan(text))
        for i, (line, head) in enumerate(lines):
            if head == [path[0]] and not line.lstrip().startswith("[["):
                new = f"{_toml_key(path[1])} = {_toml_scalar(value)}{nl}"
                return "".join(l for l, _ in lines[:i + 1]) + new + "".join(l for l, _ in lines[i + 1:])
    if len(path) not in (1, 2):
        raise ValueError(f"toml-key path {path!r}: one or two parts only")
    new = f"{'.'.join(_toml_key(p) for p in path)} = {_toml_scalar(value)}{nl}"
    lines = list(_scan(text))
    for i, (_line, head) in enumerate(lines):
        if head is not None:
            # Top-level keys must come before the first table header.
            before = "".join(l for l, _ in lines[:i])
            return before + new + (nl if not before else "") + "".join(l for l, _ in lines[i:])
    body = text if not text or text.endswith(("\n", "\r\n")) else text + nl
    return body + new


def toml_remove_key(text: str, path: list) -> str:
    """Drop the one-line assignment toml_set_key() writes (or the same key under its
    table's header); anything else is left as it is."""
    out, table, removed, first = [], None, False, False
    dotted = ".".join(path) if len(path) == 2 else None
    for line, head in _scan(text):
        if head is not None:
            table = head
        elif not removed and (
                (table is None and len(path) == 1 and _key_line(line, path[0]))
                or (table is None and dotted and re.match(
                    rf"^\s*{re.escape(path[0])}\s*\.\s*{re.escape(path[1])}\s*=", line))
                or (len(path) == 2 and table == [path[0]] and _key_line(line, path[1]))):
            removed = True
            if not out:
                first = True  # the key led the file: the blank line written after it goes too
            continue
        if first and not line.strip():
            first = False
            continue
        first = False
        out.append(line)
    result = "".join(out)
    # A table loome's key was the last thing in becomes an empty section: drop it.
    if len(path) == 2:
        try:
            if tomllib.loads(result).get(path[0]) == {}:
                result = toml_remove_table(result, [path[0]])
        except tomllib.TOMLDecodeError:
            pass
    return result


def toml_remove_table(text: str, path: list) -> str:
    """Drop the [path] section and its sub-sections.

    Blank lines before the section go with it. Comments at the end of the
    section stay: they introduce whatever follows (Codex's own writer moves
    the user's comments there).
    """
    nl = _newline(text)
    out, held, dropping = [], [], False

    def keep_trailing_comments():
        tail = []
        while held and _is_trivia(held[-1]):
            tail.insert(0, held.pop())
        out.extend(tail)

    for line, head in _scan(text):
        if head is not None:
            if dropping:
                keep_trailing_comments()
                held.clear()
            dropping = head[: len(path)] == list(path)
            if dropping:
                while out and not out[-1].strip():
                    out.pop()
        (held if dropping else out).append(line)
    if dropping:
        keep_trailing_comments()
    body = "".join(out).rstrip()
    return body + nl if body else ""


# --- a project's permissions in a clone without a repo install --------------------
# restore renders the project layer (.loome/config/permissions.json) into clone-local
# host files: a permissions-host spec's `clone_file` when it has one (a host's
# uncommitted settings file), else its usual file. The rules are owned through a
# record inside the clone's own git directory (.git/loome/), which is never
# committed and moves with the clone; a user's own identical rule stays theirs.


def clone_scope(user: Scope, clone: Path) -> Scope:
    """The scope restore writes a clone's permission rules with; its root (where the
    ownership record lives) is <git dir>/loome of that clone or worktree."""
    proc = safe_git(clone, "rev-parse", "--absolute-git-dir", check=False)
    git_dir = Path(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip() \
        else clone / ".git"
    return Scope("repo", clone, git_dir / "loome")


def _clone_specs(tree: Path, scope: Scope) -> list[dict]:
    return [dict(s, file=s.get("clone_file", s["file"])) for s in load_specs(tree, scope)
            if s.get("kind") == "permissions-host"]


def clone_permission_files(tree: Path, scope: Scope) -> list[str]:
    return sorted({host_file(s, scope) for s in _clone_specs(tree, scope)})


def clone_permissions(tree: Path, scope: Scope, policy: dict) -> tuple[list, list]:
    """(wanted, found) permission records of a clone for the project's policy."""
    want, found = [], []
    empty = not any(policy[s][d] for s in permissions.SECTIONS for d in permissions.DECISIONS)
    owned = _owned(scope)
    for spec in _clone_specs(tree, scope):
        file = host_file(spec, scope)
        if file.endswith(".json"):
            found += _permission_found(spec, scope)
        else:
            path = scope.host / file
            if path.is_file() and not path.is_symlink():
                text = path.read_text(encoding="utf-8")
                if text.split("\n", 1)[0].endswith(MANAGED_HEADER):
                    found.append({"kind": "managed-file", "file": file, "content": text})
        if empty:
            continue
        for rec in permission_records(tree, spec, scope, policy):
            if rec["kind"] == "json-list-item" and _rule_id(rec) not in owned and _on_disk(scope, rec):
                continue  # the user's own identical rule
            if rec["kind"] == "managed-file" and rec["content"].count("\n") <= 1:
                continue  # nothing this host can express (e.g. only allow rules for Codex)
            want.append(rec)
    return want, found


# --- platform trigger lifecycle managers (adapters/*/trigger/manager.py) ---------


def trigger_managers(trees: list[Path]) -> list[tuple[str, object]]:
    """Load optional trigger lifecycle managers (`adapters/*/trigger/manager.py`) from `trees`.

    Deduplicates by adapter package name (`adapters/<name>`), preferring earlier trees.
    """
    seen: dict[str, object] = {}
    for tree in trees:
        adapters_dir = tree / "adapters"
        if not adapters_dir.is_dir():
            continue
        tree_res = tree.resolve()
        for path in sorted(adapters_dir.glob("*/trigger/manager.py")):
            rel = path.relative_to(tree)
            if is_excluded(rel) or path.is_symlink() or not path.is_file():
                continue
            pkg = f"adapters/{path.parents[1].name}"
            if pkg in seen:
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(tree_res):
                continue
            mod_name = "loome_trigger_" + re.sub(r"\W", "_", pkg)
            spec = importlib.util.spec_from_file_location(mod_name, resolved)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            seen[pkg] = mod
    return sorted(seen.items())


def discover_triggers(scope: Scope, trees: list[Path]) -> list[dict]:
    """List installed loome-owned platform triggers for a user scope (read-only)."""
    if scope.kind != "user":
        return []
    state_root, _ = resolve_state_root(scope)
    found: list[dict] = []
    for pkg, mod in trigger_managers(trees):
        fn = getattr(mod, "status_triggers", None)
        if fn is None:
            continue
        res = fn(home=scope.host, state_root=state_root, loome_root=scope.root)
        for item in (res or {}).get("triggers") or ():
            found.append({
                "adapter": pkg,
                "label": str(item.get("label") or ""),
                "path": str(item.get("path") or ""),
            })
    return found


def uninstall_triggers(scope: Scope, trees: list[Path]) -> dict:
    """Unload and remove loome-owned platform triggers for a user scope."""
    if scope.kind != "user":
        return {"removed": [], "unloaded": [], "errors": []}
    state_root, _ = resolve_state_root(scope)
    removed: list[dict] = []
    unloaded: list[dict] = []
    errors: list[str] = []
    for _pkg, mod in trigger_managers(trees):
        fn = getattr(mod, "uninstall_triggers", None)
        if fn is None:
            continue
        res = fn(home=scope.host, state_root=state_root) or {}
        removed.extend(res.get("removed") or ())
        unloaded.extend(res.get("unloaded") or ())
        errors.extend(res.get("errors") or ())
    return {"removed": removed, "unloaded": unloaded, "errors": errors}


def doctor_triggers(tree: Path, scope: Scope) -> tuple[list[str], list[str], list[str]]:
    """Run platform trigger health checks for `loome doctor`: `(problems, warnings, info)`."""
    if scope.kind != "user":
        return [], [], []
    state_root, _ = resolve_state_root(scope)
    ctx = {
        "kind": scope.kind,
        "root": str(scope.root),
        "host": str(scope.host),
        "state_root": str(state_root),
    }
    problems: list[str] = []
    warnings: list[str] = []
    info: list[str] = []
    for _pkg, mod in trigger_managers([tree]):
        fn = getattr(mod, "doctor_check", None)
        if fn is None:
            continue
        p_list, w_list, i_list = fn(ctx)
        problems.extend(p_list or ())
        warnings.extend(w_list or ())
        info.extend(i_list or ())
    return problems, warnings, info

