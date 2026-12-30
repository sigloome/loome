"""Read-only plugin inspection for `loome plugins list` and `loome doctor` (standard library only).

Calls `core.workflow.plugins.resolve()` without importing plugin code or writing anything.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from . import extensions, projectcfg
from .common import LOCAL_NAME, USER_NAME, LoomeError, Scope, resolve_state_root

_SAFE_ENV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _load_plugins_module(code_root: Path):
    """Import `core.workflow.plugins` from `code_root` (trusted launcher tree)."""
    root_str = str(code_root.resolve())
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    from core.workflow import plugins as plugins_mod  # noqa: PLC0415
    return plugins_mod


def _read_json_nosymlink(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not os.path.lexists(path):
        return None, None
    if path.is_symlink() or path.parent.is_symlink():
        return None, f"refusing symlinked config {path}"
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"ignoring unreadable config {path}: {exc}"
    if not isinstance(data, dict):
        return None, None
    return data, None


def plugin_roots(scope: Scope, code_root: Path) -> list[tuple[str, Path]]:
    roots: list[tuple[str, Path]] = []
    adapters = code_root / "adapters"
    if not adapters.is_symlink() and adapters.is_dir():
        roots.append(("adapters", adapters))
    if scope.kind == "user":
        for label, path in (
            ("user", scope.root / USER_NAME / "plugins"),
            ("external", scope.root / LOCAL_NAME / "external"),
        ):
            if not path.is_symlink() and path.is_dir():
                roots.append((label, path))
    else:
        ext = scope.root / LOCAL_NAME / "external"
        if not ext.is_symlink() and ext.is_dir():
            roots.append(("external", ext))
    return roots


def _layers_for_scope(
    scope: Scope,
    plugins_mod: Any,
    project_config_path: Path | None = None,
) -> tuple[list[Any], list[str]]:
    layers: list[Any] = []
    warnings: list[str] = []

    if project_config_path is not None:
        pdata, err = _read_json_nosymlink(project_config_path)
        if err:
            warnings.append(err)
        elif pdata is not None and "plugins" in pdata:
            layers.append(plugins_mod.Layer(plugins_mod.PROJECT, str(project_config_path), pdata.get("plugins")))

    def _safe_resolve(p: Path) -> Path:
        try:
            return p.resolve()
        except OSError:
            return p

    # Machine layer: install's local/environment.json (and state_root/environment.json if distinct).
    env_name: str | None = None
    machine_candidates: list[Path] = [scope.root / LOCAL_NAME / extensions.ENVIRONMENT_FILE]
    try:
        state_root, _origin = resolve_state_root(scope)
    except LoomeError:
        state_root = scope.root / LOCAL_NAME
    sr_env = state_root / extensions.ENVIRONMENT_FILE
    if _safe_resolve(sr_env) != _safe_resolve(machine_candidates[0]):
        machine_candidates.append(sr_env)

    seen_machine: set[Path] = set()
    for mpath in machine_candidates:
        rp = _safe_resolve(mpath) if os.path.lexists(mpath) else mpath
        if rp in seen_machine:
            continue
        seen_machine.add(rp)
        mdata, err = _read_json_nosymlink(mpath)
        if err:
            warnings.append(err)
            continue
        if mdata is None:
            continue
        raw_env = mdata.get("env")
        if isinstance(raw_env, str) and _SAFE_ENV_RE.fullmatch(raw_env.strip()):
            env_name = raw_env.strip()
        if "plugins" in mdata:
            layers.append(plugins_mod.Layer(plugins_mod.MACHINE, str(mpath), mdata.get("plugins")))

    # Person layer: <install>/user/environments/<env>.json when env is known.
    if env_name:
        envs_dir = scope.root / USER_NAME / "environments"
        pfile = envs_dir / f"{env_name}.json"
        if not envs_dir.is_symlink() and not pfile.is_symlink() and pfile.is_file():
            try:
                inside = pfile.resolve().is_relative_to(envs_dir.resolve())
            except OSError:
                inside = False
            if inside:
                pdata, err = _read_json_nosymlink(pfile)
                if err:
                    warnings.append(err)
                elif pdata is not None and "plugins" in pdata:
                    layers.append(plugins_mod.Layer(plugins_mod.PERSON, str(pfile), pdata.get("plugins")))

    # Autopilot layer: <state-root>/config/autopilot.json (gates and legacy auto_pass only).
    ap_path = state_root / "config" / "autopilot.json"
    adata, err = _read_json_nosymlink(ap_path)
    if err:
        warnings.append(err)
    elif adata is not None:
        raw_gates = adata.get("gates")
        auto_pass = tuple(
            sorted(
                g for g, v in (raw_gates.items() if isinstance(raw_gates, dict) else ())
                if isinstance(v, dict) and v.get("auto_pass") is True
            )
        )
        if "plugins" in adata or auto_pass:
            layers.append(
                plugins_mod.Layer(
                    plugins_mod.AUTOPILOT,
                    str(ap_path),
                    adata.get("plugins"),
                    auto_pass=auto_pass,
                )
            )

    return layers, warnings


def static_provider_problems(res: Any, plugins_mod: Any) -> list[str]:
    """Static exclusive-port selection checks without importing plugin code."""
    problems: list[str] = []
    chosen = {port: objs[0][0] for port, objs in res.providers.items() if objs}
    active_ids = set(res.load_order)
    for port in plugins_mod.EXCLUSIVE_PORTS:
        cands = [
            pid for pid in res.load_order
            if pid in active_ids and port in res.plugins[pid].provided_ports
        ]
        want = chosen.get(port)
        if want is not None:
            if port == "orchestration" and want == "local" and "local" not in res.plugins:
                continue
            if want not in cands:
                problems.append(
                    f"providers.{port}: {want!r} is selected but no enabled valid plugin "
                    "of that id provides it"
                )
        elif len(cands) > 1:
            problems.append(
                f"providers.{port}: {', '.join(cands)} all provide it; select one in plugins.providers"
            )
    return problems


def resolve_for_scope(
    scope: Scope,
    code_root: Path,
    project_config_path: Path | None = None,
) -> tuple[Any, list[str], list[str]]:
    """Return `(Resolution, extra_problems, extra_warnings)` for `scope` without importing plugins."""
    plugins_mod = _load_plugins_module(code_root)
    roots = plugin_roots(scope, code_root)
    layers, layer_warnings = _layers_for_scope(scope, plugins_mod, project_config_path)
    res = plugins_mod.resolve(roots, layers)
    extra_problems = static_provider_problems(res, plugins_mod)
    return res, extra_problems, layer_warnings


def _find_project_config(scope: Scope, explicit_project: Path | None) -> Path | None:
    if explicit_project is not None:
        raw_p = explicit_project.expanduser()
        if raw_p.is_symlink():
            raise LoomeError(f"--project {explicit_project}: refusing symlinked path")
        p = raw_p.resolve()
        if p.is_file():
            return p
        found = projectcfg.project_config(p, scope.root if scope.kind == "user" else None)
        if found and (found.config_dir / "project.json").is_file():
            return found.config_dir / "project.json"
        cand = p / ".loome" / "config" / "project.json"
        if cand.is_file():
            return cand
        raise LoomeError(f"--project {explicit_project}: no project.json found")
    if scope.kind == "repo":
        cand = scope.host / ".loome" / "config" / "project.json"
        return cand if cand.is_file() else None
    top = extensions.git_toplevel(Path.cwd())
    if top is not None:
        found = projectcfg.project_config(top, scope.root)
        cand = (found.config_dir if found else top / ".loome" / "config") / "project.json"
        if cand.is_file():
            return cand
    return None


def _dep_entries(plugin: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for port_dep in plugin.requires.ports:
        key = f"port:{port_dep.port}"
        resolved = list(plugin.resolved_deps.get(key) or [])
        status = "ok" if resolved else ("optional-missing" if port_dep.optional else "unsatisfied")
        out.append({
            "kind": "port",
            "target": port_dep.port,
            "optional": port_dep.optional,
            "resolved": resolved,
            "status": status if plugin.enabled else "disabled",
        })
    for pdep in plugin.requires.plugins:
        key = f"plugin:{pdep.id}"
        resolved = list(plugin.resolved_deps.get(key) or [])
        status = "ok" if resolved else ("optional-missing" if pdep.optional else "unsatisfied")
        entry: dict[str, Any] = {
            "kind": "plugin",
            "target": pdep.id,
            "optional": pdep.optional,
            "resolved": resolved,
            "status": status if plugin.enabled else "disabled",
        }
        if pdep.version:
            entry["version"] = pdep.version
        out.append(entry)
    return out


def _provides_summary(plugin: Any) -> list[str]:
    items: list[str] = []
    for entry in plugin.provides:
        if "provider" in entry:
            items.append(f"port:{entry['provider']}")
        elif "point" in entry:
            items.append(f"point:{entry['point']}")
        elif "pointers" in entry:
            items.append(f"pointers:{entry['pointers']}")
    return items


def _serialize_plugin(plugin: Any) -> dict[str, Any]:
    return {
        "id": plugin.id,
        "version": plugin.version,
        "root": plugin.root,
        "path": str(plugin.path),
        "enabled": plugin.enabled,
        "enabled_position": plugin.position,
        "load_position": plugin.load_position,
        "provides": _provides_summary(plugin),
        "requires": _dep_entries(plugin),
        "config_layers": list(plugin.config_layers),
        "reasons": list(plugin.reasons),
        "degraded_reasons": list(plugin.degraded_reasons),
    }


def add_parser(sub) -> None:
    p = sub.add_parser("plugins", help="inspect discovered loome plugins, dependencies and load order (read-only)")
    psub = p.add_subparsers(dest="plugins_action", required=True)
    lst = psub.add_parser("list", help="list plugins, provides, requires, load order and diagnostics")
    g = lst.add_mutually_exclusive_group()
    g.add_argument("--user", action="store_true", help="the user-level install (~/.loome/)")
    g.add_argument("--repo", metavar="ROOT", help="the repo install at ROOT/.loome/")
    lst.add_argument("--project", type=Path, help="project root or project.json to include as the project layer")
    lst.add_argument("--json", action="store_true", help="print structured JSON")


def run(scope: Scope, code_root: Path, args, out) -> int:
    proj_cfg = _find_project_config(scope, getattr(args, "project", None))
    res, extra_problems, extra_warnings = resolve_for_scope(scope, code_root, proj_cfg)
    problems = list(res.problems) + extra_problems
    warnings = list(res.warnings) + extra_warnings

    # Present active plugins in load order first, then other enabled, then disabled sorted by id.
    seen: set[str] = set()
    ordered_plugins: list[Any] = []
    for pid in res.load_order:
        if pid in res.plugins and pid not in seen:
            ordered_plugins.append(res.plugins[pid])
            seen.add(pid)
    for pid in res.order:
        if pid in res.plugins and pid not in seen:
            ordered_plugins.append(res.plugins[pid])
            seen.add(pid)
    for pid in sorted(res.plugins):
        if pid not in seen:
            ordered_plugins.append(res.plugins[pid])
            seen.add(pid)

    if args.json:
        payload = {
            "scope": scope.label(),
            "project_config": str(proj_cfg) if proj_cfg else None,
            "order": list(res.order),
            "load_order": list(res.load_order),
            "plugins": [_serialize_plugin(p) for p in ordered_plugins],
            "problems": problems,
            "warnings": warnings,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False), file=out)
        return 0

    print(f"loome plugins: {scope.label()}", file=out)
    if not ordered_plugins:
        print("  (no plugins discovered)", file=out)
    for plugin in ordered_plugins:
        state = "enabled" if plugin.enabled else "disabled"
        if plugin.enabled and plugin.reasons:
            state = "blocked"
        elif plugin.enabled and plugin.degraded_reasons:
            state = "degraded"
        pos = (
            f"#{plugin.position}->#{plugin.load_position}"
            if plugin.position is not None and plugin.load_position is not None
            else (f"#{plugin.position}->-" if plugin.position is not None else "-")
        )
        provides = ", ".join(_provides_summary(plugin)) or "-"
        print(f"  {plugin.id:20} {plugin.version:8} {state:8} {pos:9} [{plugin.root}] provides: {provides}", file=out)
        deps = _dep_entries(plugin)
        if deps:
            parts = []
            for d in deps:
                opt = "?" if d["optional"] else ""
                ver = f"({d['version']})" if d.get("version") else ""
                via = f"={','.join(d['resolved'])}" if d["resolved"] else f"[{d['status']}]"
                parts.append(f"{d['kind']}:{d['target']}{ver}{opt}{via}")
            print(f"    requires: {', '.join(parts)}", file=out)
        if plugin.config_layers:
            print(f"    layers:   {', '.join(plugin.config_layers)}", file=out)
        for msg in plugin.degraded_reasons:
            print(f"    degraded: {msg}", file=out)
        for msg in plugin.reasons:
            print(f"    reason:   {msg}", file=out)
    for w in warnings:
        print(f"WARN    {w}", file=out)
    for prob in problems:
        print(f"PROBLEM {prob}", file=out)
    return 0
