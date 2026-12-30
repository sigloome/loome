"""Plugin manifests, config layers, dependency resolution and loading (standard library only).

The contract is docs/design/plugin-contract.md. Callers say where plugins may be found (`roots`,
the only places code is loaded from) and which config layers apply; nothing here discovers either
and nothing here writes.
"""

from __future__ import annotations

import copy
import hashlib
import heapq
import importlib
import json
import os
import pkgutil
import re
import sys
import types
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .registry import EXCLUSIVE_PORTS, PLUGIN_API, POINTS, PORTS, Registry

MANIFEST = "plugin.json"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?$")
SEMVER_CLAUSE_RE = re.compile(
    r"^\s*(>=|<=|==|!=|>|<)\s*(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)\s*$"
)
IMPL_RE = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*:[A-Za-z_]\w*(\.[A-Za-z_]\w*)*$")
RANGE_RE = re.compile(r"^\s*(>=|<=|==|>|<)\s*(\d+)\s*$")

GATE_MODES = ("off", "observe", "suggest", "enforce")  # loosest first
_AUTOPILOT_MAY_SET = ("observe", "suggest")  # D-a76ab94e: how far the machine may loosen a gate

# Layer kinds, in the order they apply. AUTOPILOT is the machine layer's autopilot.json: gates only.
PROJECT, PERSON, MACHINE, AUTOPILOT = "project", "person", "machine", "autopilot"
_ORDER = (PROJECT, PERSON, MACHINE, AUTOPILOT)

_SCHEMA_KEYS = {"type", "properties", "required", "additionalProperties", "enum", "default",
                "minimum", "maximum", "items", "x-loome-tighten", "x-loome-optional",
                "title", "description", "$schema"}
_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float),
          "boolean": bool, "null": type(None)}
_SKIP_DISCOVER_DIRS = frozenset({"__pycache__", "node_modules"})


class PluginError(ValueError):
    """A manifest or schema that cannot be used."""


@dataclass(frozen=True)
class PortDep:
    port: str
    optional: bool = False


@dataclass(frozen=True)
class PluginDep:
    id: str
    version: str = ""
    optional: bool = False


@dataclass(frozen=True)
class Requires:
    ports: tuple[PortDep, ...] = ()
    plugins: tuple[PluginDep, ...] = ()


@dataclass
class Layer:
    kind: str  # PROJECT, PERSON, MACHINE or AUTOPILOT
    label: str  # the file it came from, for messages
    plugins: Any = None  # that file's `plugins` value
    auto_pass: tuple[str, ...] = ()  # AUTOPILOT: gates with the older `auto_pass: true`


@dataclass
class Plugin:
    id: str
    root: str  # which known root it was found in
    path: Path
    version: str = ""
    provides: list[dict] = field(default_factory=list)
    requires: Requires = field(default_factory=Requires)
    schema: dict = field(default_factory=dict)
    enabled: bool = False
    position: int | None = None  # 1-based place in `plugins.enabled`
    load_position: int | None = None  # 1-based place in topological `load_order`
    config: dict = field(default_factory=dict)
    config_layers: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)  # why it cannot load
    degraded_reasons: list[str] = field(default_factory=list)  # unsatisfied/failed optional deps
    resolved_deps: dict[str, list[str]] = field(default_factory=dict)  # "port:X"/"plugin:Y" -> ids
    loaded: bool = False

    @property
    def gates(self) -> dict:
        gates = (self.schema.get("properties") or {}).get("gates")
        return (gates.get("properties") or {}) if isinstance(gates, dict) else {}

    @property
    def provided_ports(self) -> tuple[str, ...]:
        return tuple(entry["provider"] for entry in self.provides if "provider" in entry)


@dataclass
class Resolution:
    plugins: dict[str, Plugin] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)  # merged `enabled`, in config order
    load_order: list[str] = field(default_factory=list)  # topologically sorted active plugin ids
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    registry: Registry = field(default_factory=Registry)
    providers: dict[str, list[tuple[str, Any]]] = field(default_factory=dict)  # port -> active
    # Internal dependency groups for runtime load cascade:
    # pid -> [(req_key, optional, resolved_provider_ids, kind)]
    _dep_groups: dict[str, list[tuple[str, bool, list[str], str]]] = field(
        default_factory=dict, repr=False
    )

    def provider(self, port: str) -> Any | None:
        """Single active provider object for an exclusive port, or None when absent."""
        items = self.providers.get(port) or []
        return items[0][1] if len(items) == 1 else None

    def active_providers(self, port: str) -> list[tuple[str, Any]]:
        """All active `(plugin_id, provider_obj)` pairs for `port`."""
        return list(self.providers.get(port) or [])


# --- semver and manifest --------------------------------------------------------

def core_satisfies(spec: str, api: int = PLUGIN_API) -> bool:
    """Whether the plugin API major `api` is inside a range such as `>=1,<2`."""
    ok = True
    for part in str(spec).split(","):
        m = RANGE_RE.match(part)
        if not m:
            raise PluginError(f"requires_core {spec!r}: use comparisons such as '>=1,<2'")
        n = int(m.group(2))
        ok &= {">=": api >= n, "<=": api <= n, "==": api == n, ">": api > n, "<": api < n}[m.group(1)]
    return ok


def _parse_semver(version: str) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    """Parse SemVer 2.0.0 into a total-order comparison key (ignoring +build metadata)."""
    if not isinstance(version, str):
        raise PluginError(f"invalid semver {version!r}")
    m = SEMVER_RE.match(version)
    if not m:
        raise PluginError(f"invalid semver {version!r}")
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre_raw = m.group(4)
    if pre_raw is None:
        return (major, minor, patch, 1, ())
    tokens: list[tuple[int, int | str]] = []
    for part in pre_raw.split("."):
        if not part:
            raise PluginError(f"invalid semver {version!r}: empty pre-release identifier")
        if part.isdigit():
            if len(part) > 1 and part.startswith("0"):
                raise PluginError(f"invalid semver {version!r}: numeric pre-release leading zero")
            tokens.append((0, int(part)))
        else:
            tokens.append((1, part))
    return (major, minor, patch, 0, tuple(tokens))


def _parse_semver_spec(spec: str) -> list[tuple[str, tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]]]:
    """Parse comma-separated SemVer comparators such as `>=0.1.0,<1.0.0`."""
    if not isinstance(spec, str) or not spec.strip():
        raise PluginError(f"version range {spec!r}: use comparators such as '>=0.1.0,<1.0.0'")
    clauses = []
    for part in spec.split(","):
        m = SEMVER_CLAUSE_RE.match(part)
        if not m:
            raise PluginError(f"version range {spec!r}: use comparators such as '>=0.1.0,<1.0.0'")
        clauses.append((m.group(1), _parse_semver(m.group(2))))
    return clauses


def semver_satisfies(version: str, spec: str) -> bool:
    """Whether SemVer 2.0.0 `version` satisfies comma-separated comparator range `spec`."""
    v = _parse_semver(version)
    for op, bound in _parse_semver_spec(spec):
        matched = {
            ">=": v >= bound,
            "<=": v <= bound,
            "==": v == bound,
            "!=": v != bound,
            ">": v > bound,
            "<": v < bound,
        }[op]
        if not matched:
            return False
    return True


def _inside(base: Path, rel: Any, what: str) -> Path:
    if not isinstance(rel, str) or not rel:
        raise PluginError(f"{what}: must be a path inside the plugin")
    path = base / rel
    if not path.is_file() or not path.resolve().is_relative_to(base.resolve()):
        raise PluginError(f"{what}: {rel} is not a file inside the plugin")
    return path


def _read_object(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PluginError(f"{path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise PluginError(f"{path.name}: must be an object")
    return data


def read_manifest(directory: Path, root: str) -> Plugin | None:
    """The loome plugin in `directory`; None when it has no plugin.json with a `loome` namespace
    (another tool's plugin)."""
    path = directory / MANIFEST
    if not path.is_file():
        return None
    data = _read_object(path)
    extensions = data.get("extensions")
    loome = extensions.get("loome") if isinstance(extensions, dict) else None
    if loome is None:
        return None
    if not isinstance(loome, dict):
        raise PluginError("extensions.loome must be an object")
    pid = loome.get("id")
    if not isinstance(pid, str) or not ID_RE.match(pid):
        raise PluginError("extensions.loome.id: lower-case letters, digits, '.', '_' or '-'")
    plugin = Plugin(pid, root, directory)
    try:
        extra = sorted(set(loome) - {"id", "requires_core", "provides", "requires", "config_schema"})
        if extra:
            raise PluginError(f"unknown keys in extensions.loome: {', '.join(extra)}")
        version = data.get("version")
        if not isinstance(version, str) or not SEMVER_RE.match(version):
            raise PluginError("version: a top-level semver such as 0.1.0 is required")
        _parse_semver(version)
        plugin.version = version
        requires_core = loome.get("requires_core")
        if not isinstance(requires_core, str):
            raise PluginError("requires_core is required")
        if not core_satisfies(requires_core):
            raise PluginError(f"requires_core {requires_core} is not satisfied by plugin API {PLUGIN_API}")
        provides = loome.get("provides")
        if not isinstance(provides, list):
            raise PluginError("provides must be a list")
        for entry in provides:
            plugin.provides.append(_check_provides(directory, entry))
        if "requires" in loome:
            plugin.requires = _check_requires(pid, plugin.provides, loome["requires"])
        if "config_schema" in loome:
            plugin.schema = _read_object(_inside(directory, loome["config_schema"], "config_schema"))
            check_schema(plugin.schema)
    except PluginError as exc:
        plugin.reasons.append(str(exc))
    return plugin


def _check_provides(directory: Path, entry: Any) -> dict:
    keys = set(entry) if isinstance(entry, dict) else set()
    if keys == {"pointers"}:
        _read_object(_inside(directory, entry["pointers"], "pointers"))
        return entry
    for kind, known, what in (("point", POINTS, "extension point"), ("provider", PORTS, "port")):
        if keys == {kind, "impl"}:
            if not isinstance(entry[kind], str) or entry[kind] not in known:
                raise PluginError(f"unknown {what} {entry[kind]!r}")
            if not isinstance(entry["impl"], str) or not IMPL_RE.match(entry["impl"]):
                raise PluginError(f"impl {entry['impl']!r}: use 'pkg.mod:attr'")
            return entry
    raise PluginError('each provides entry is {"point","impl"}, {"provider","impl"} or {"pointers"}')


def _check_requires(pid: str, provides: list[dict], raw: Any) -> Requires:
    if not isinstance(raw, dict):
        raise PluginError("requires must be an object with optional 'ports' and 'plugins' lists")
    extra = sorted(set(raw) - {"ports", "plugins"})
    if extra:
        raise PluginError(f"unknown keys in requires: {', '.join(extra)}")
    provided_ports = {entry["provider"] for entry in provides if "provider" in entry}

    port_deps: list[PortDep] = []
    if "ports" in raw:
        raw_ports = raw["ports"]
        if not isinstance(raw_ports, list):
            raise PluginError("requires.ports must be a list of objects")
        seen_ports: set[str] = set()
        for entry in raw_ports:
            if not isinstance(entry, dict):
                raise PluginError('each requires.ports entry must be an object {"port", "optional"?}')
            bad_keys = sorted(set(entry) - {"port", "optional"})
            if bad_keys:
                raise PluginError(f"unknown keys in requires.ports entry: {', '.join(bad_keys)}")
            port = entry.get("port")
            if not isinstance(port, str) or port not in PORTS:
                raise PluginError(f"requires.ports: unknown port {port!r}")
            opt = entry.get("optional", False)
            if not isinstance(opt, bool):
                raise PluginError(f"requires.ports.{port}: optional must be true or false")
            if port in seen_ports:
                raise PluginError(f"requires.ports: duplicate port {port!r}")
            if port in provided_ports:
                raise PluginError(f"requires.ports: plugin {pid!r} cannot require port {port!r} that it provides")
            seen_ports.add(port)
            port_deps.append(PortDep(port=port, optional=opt))

    plugin_deps: list[PluginDep] = []
    if "plugins" in raw:
        raw_plugins = raw["plugins"]
        if not isinstance(raw_plugins, list):
            raise PluginError("requires.plugins must be a list of objects")
        seen_ids: set[str] = set()
        for entry in raw_plugins:
            if not isinstance(entry, dict):
                raise PluginError('each requires.plugins entry must be an object {"id", "version"?, "optional"?}')
            bad_keys = sorted(set(entry) - {"id", "version", "optional"})
            if bad_keys:
                raise PluginError(f"unknown keys in requires.plugins entry: {', '.join(bad_keys)}")
            dep_id = entry.get("id")
            if not isinstance(dep_id, str) or not ID_RE.match(dep_id):
                raise PluginError(f"requires.plugins: invalid plugin id {dep_id!r}")
            if dep_id == pid:
                raise PluginError(f"requires.plugins: plugin {pid!r} cannot require itself")
            if dep_id in seen_ids:
                raise PluginError(f"requires.plugins: duplicate plugin {dep_id!r}")
            version = ""
            if "version" in entry:
                version_raw = entry["version"]
                if not isinstance(version_raw, str):
                    raise PluginError(f"requires.plugins.{dep_id}: version must be a comparator range string")
                _parse_semver_spec(version_raw)
                version = version_raw
            opt = entry.get("optional", False)
            if not isinstance(opt, bool):
                raise PluginError(f"requires.plugins.{dep_id}: optional must be true or false")
            seen_ids.add(dep_id)
            plugin_deps.append(PluginDep(id=dep_id, version=version, optional=opt))

    return Requires(ports=tuple(port_deps), plugins=tuple(plugin_deps))


# --- config schema --------------------------------------------------------------

def check_schema(schema: dict) -> None:
    """Refuse anything outside the supported JSON Schema subset."""
    _check_node(schema, "config_schema", in_items=False)
    if schema.get("type", "object") != "object":
        raise PluginError("config_schema: the top level must be an object")
    gates = (schema.get("properties") or {}).get("gates")
    if gates is None:
        return
    if gates.get("type", "object") != "object" or gates.get("additionalProperties", False) is not False:
        raise PluginError("config_schema.gates: an object of declared gates only")
    for name, gate in (gates.get("properties") or {}).items():
        where = f"config_schema.gates.{name}"
        if gate.get("x-loome-tighten") != list(GATE_MODES):
            raise PluginError(f'{where}: x-loome-tighten must be {json.dumps(list(GATE_MODES))}')
        if gate.get("default", "enforce") not in GATE_MODES:
            raise PluginError(f"{where}: unknown default mode")
        if gate.get("default") == "off" and gate.get("x-loome-optional") is not True:
            raise PluginError(f"{where}: only an x-loome-optional gate may be off")


def _check_node(node: Any, where: str, in_items: bool, is_gate: bool = False) -> None:
    if not isinstance(node, dict):
        raise PluginError(f"{where}: a schema must be an object")
    extra = sorted(set(node) - _SCHEMA_KEYS)
    if extra:
        raise PluginError(f"{where}: unsupported keywords {', '.join(extra)}")
    types_ = node.get("type", [])
    if not all(isinstance(t, str) and t in _TYPES for t in (types_ if isinstance(types_, list) else [types_])):
        raise PluginError(f"{where}: unknown type")
    if not isinstance(node.get("additionalProperties", False), bool):
        raise PluginError(f"{where}: additionalProperties must be true or false")
    required = node.get("required", [])
    if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
        raise PluginError(f"{where}: required must be a list of names")
    if not isinstance(node.get("enum", []), list):
        raise PluginError(f"{where}: enum must be a list")
    for key in ("minimum", "maximum"):
        if key in node and (isinstance(node[key], bool) or not isinstance(node[key], (int, float))):
            raise PluginError(f"{where}: {key} must be a number")
    if "x-loome-tighten" in node:
        order = node["x-loome-tighten"]
        if in_items:
            raise PluginError(f"{where}: x-loome-tighten cannot be used inside items")
        if order is not True and not (isinstance(order, list) and order
                                      and all(isinstance(v, str) for v in order)):
            raise PluginError(f"{where}: x-loome-tighten is true or a list of values, loosest first")
        # Without a default there is no value a later layer could be measured against.
        if not is_gate and not _in_order(node.get("default"), order):
            raise PluginError(f"{where}: a tighten-only key needs a default from its order")
    properties = node.get("properties", {})
    if not isinstance(properties, dict):
        raise PluginError(f"{where}: properties must be an object")
    for name, sub in properties.items():
        _check_node(sub, f"{where}.{name}", in_items, is_gate=where == "config_schema.gates")
    if "items" in node:
        _check_node(node["items"], f"{where}[]", True)


def validate(schema: dict, value: Any, where: str = "") -> list[str]:
    """Why `value` does not fit `schema`; each message names the key."""
    at = where or "config"
    types_ = schema.get("type", "object" if "properties" in schema else None)
    if types_ is not None:
        names = types_ if isinstance(types_, list) else [types_]
        if not any(isinstance(value, _TYPES[t]) and not (isinstance(value, bool) and t in ("integer", "number"))
                   for t in names):
            return [f"{at}: must be {' or '.join(names)}"]
    if "enum" in schema and not any(type(v) is type(value) and v == value for v in schema["enum"]):
        return [f"{at}: must be one of {json.dumps(schema['enum'])}"]
    if "x-loome-tighten" in schema and not _in_order(value, schema["x-loome-tighten"]):
        return [f"{at}: not a value of its tighten-only order"]
    out: list[str] = []
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            out.append(f"{at}: below the minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            out.append(f"{at}: above the maximum {schema['maximum']}")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in value:
                out.append(f"{_join(where, name)}: required")
        for name, sub in value.items():
            if name in properties:
                out += validate(properties[name], sub, _join(where, name))
            elif not schema.get("additionalProperties", False):
                out.append(f"{_join(where, name)}: unknown key")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            out += validate(schema["items"], item, f"{at}[{i}]")
    return out


def _join(where: str, name: str) -> str:
    return f"{where}.{name}" if where else name


def _in_order(value: Any, order: Any) -> bool:
    return type(value) is bool if order is True else isinstance(value, str) and value in order


def defaults(schema: dict) -> Any:
    out = {}
    for name, sub in (schema.get("properties") or {}).items():
        if "default" in sub:
            out[name] = copy.deepcopy(sub["default"])
        elif "properties" in sub:
            inner = defaults(sub)
            if inner:
                out[name] = inner
    return out


def _initial(schema: dict) -> dict:
    """Schema defaults; a gate with none is `enforce`."""
    out = defaults(schema)
    gates = (schema.get("properties") or {}).get("gates") or {}
    for name in gates.get("properties") or {}:
        out.setdefault("gates", {}).setdefault(name, "enforce")
    return out


def _guarded(schema: dict) -> bool:
    return "x-loome-tighten" in schema or any(_guarded(s) for s in (schema.get("properties") or {}).values())


def _apply(schema: dict, current: dict, incoming: dict, kind: str, where: str,
           rejected: list[str], is_gates: bool = False) -> None:
    """Merge one layer's values into `current`, keeping tighten-only keys from moving down."""
    properties = schema.get("properties") or {}
    for name, value in incoming.items():
        sub = properties.get(name) or {}
        at = _join(where, name)
        if "x-loome-tighten" in sub:
            order = sub["x-loome-tighten"]
            if is_gates and value == "off" and sub.get("x-loome-optional") is not True:
                rejected.append(f"{at}: 'off' is only for x-loome-optional gates")
                continue
            old = current.get(name)
            if kind != PROJECT and _in_order(value, order) and _in_order(old, order):
                rank = [False, True] if order is True else order
                loosens = rank.index(value) < rank.index(old)
                if loosens and not (is_gates and kind == AUTOPILOT and value in _AUTOPILOT_MAY_SET):
                    rejected.append(f"{at}: {json.dumps(value)} would loosen {json.dumps(old)}; "
                                    "this layer may only tighten it")
                    continue
            current[name] = copy.deepcopy(value)
        elif _guarded(sub):
            # A scalar or null here would drop the tighten-only keys under it.
            if not isinstance(value, dict):
                rejected.append(f"{at}: must be an object (it holds tighten-only keys)")
                continue
            _apply(sub, current.setdefault(name, {}), value, kind, at, rejected,
                   is_gates=not where and name == "gates")
        else:
            current[name] = _merge(current.get(name), value)


def _merge(base: Any, over: Any) -> Any:
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for key, value in over.items():
            out[key] = _merge(base.get(key), value)
        return out
    return copy.deepcopy(over)


# --- discovery and layers -------------------------------------------------------

def _is_safe_inside(path: Path, base_resolved: Path) -> bool:
    """True when `path` is not a symlink and resolves inside `base_resolved`."""
    try:
        if path.is_symlink():
            return False
        return path.resolve().is_relative_to(base_resolved)
    except OSError:
        return False


def _discover_dirs(base: Path) -> list[Path]:
    """Bounded depth-2 plugin directories under `base` (skips symlinks, hidden and cache dirs).

    When a direct child directory holds `plugin.json`, it is checked as a depth-1 plugin and not
    descended into. Otherwise its immediate child directories with `plugin.json` are checked
    (e.g. `adapters/macos/sysmon/plugin.json`). Symlinked directories or manifests and any path
    escaping `base` are skipped.
    """
    candidates: list[Path] = []
    try:
        if base.is_symlink():
            return candidates
        base_resolved = base.resolve()
        children = sorted(base.iterdir())
    except OSError:
        return candidates
    for child in children:
        if child.name.startswith(".") or child.name in _SKIP_DISCOVER_DIRS:
            continue
        if not _is_safe_inside(child, base_resolved):
            continue
        try:
            if not child.is_dir():
                continue
        except OSError:
            continue
        manifest = child / MANIFEST
        try:
            has_manifest = os.path.lexists(manifest)
        except OSError:
            continue
        if has_manifest:
            try:
                if _is_safe_inside(manifest, base_resolved) and manifest.is_file():
                    candidates.append(child)
            except OSError:
                pass
            continue
        try:
            subs = sorted(child.iterdir())
        except OSError:
            continue
        for sub in subs:
            if sub.name.startswith(".") or sub.name in _SKIP_DISCOVER_DIRS:
                continue
            if not _is_safe_inside(sub, base_resolved):
                continue
            try:
                if not sub.is_dir():
                    continue
            except OSError:
                continue
            sub_manifest = sub / MANIFEST
            try:
                if (
                    os.path.lexists(sub_manifest)
                    and _is_safe_inside(sub_manifest, base_resolved)
                    and sub_manifest.is_file()
                ):
                    candidates.append(sub)
            except OSError:
                continue
    return candidates


def discover(roots: list[tuple[str, Path]]) -> tuple[dict[str, Plugin], list[str]]:
    """Plugins in the depth-1 and depth-2 subdirectories of each root; first root holding an id wins."""
    found: dict[str, Plugin] = {}
    problems: list[str] = []
    for label, base in roots:
        base = Path(base)
        if not base.is_dir():
            continue
        for directory in _discover_dirs(base):
            try:
                plugin = read_manifest(directory, label)
            except PluginError as exc:
                problems.append(f"{directory}: invalid manifest: {exc}")
                continue
            if plugin is None:
                continue
            if plugin.id in found:
                problems.append(f"{directory}: id {plugin.id!r} is already taken by "
                                f"{found[plugin.id].path}; this one is ignored")
                continue
            found[plugin.id] = plugin
            problems += [f"{plugin.id}: {r}" for r in plugin.reasons]
    return found, problems


def _section(layer: Layer, problems: list[str]) -> dict:
    """The layer's `plugins` value with wrongly shaped parts reported and dropped."""
    raw = layer.plugins
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        problems.append(f"{layer.label}: 'plugins' must be an object")
        return {}
    allowed = {"config"} if layer.kind == AUTOPILOT else {"enabled", "disabled", "providers", "config"}
    out = {}
    for key, value in raw.items():
        if key not in allowed:
            problems.append(f"{layer.label}: plugins.{key} is not read here")
        elif key in ("enabled", "disabled"):
            if isinstance(value, list) and all(isinstance(v, str) for v in value):
                out[key] = value
            else:
                problems.append(f"{layer.label}: plugins.{key} must be a list of ids")
        elif not isinstance(value, dict):
            problems.append(f"{layer.label}: plugins.{key} must be an object")
        else:
            out[key] = value
    return out


def _provides_port(plugin: Plugin, port: str) -> bool:
    return port in plugin.provided_ports


def _depends_on_target(
    start: str,
    target: str,
    enabled_set: set[str],
    found: dict[str, Plugin],
    selected: dict[str, str],
    visiting: set[str] | None = None,
) -> bool:
    """True when removing `target` from `enabled_set` breaks a required dependency of `start`."""
    if start == target:
        return True
    if start not in enabled_set or start not in found:
        return False
    seen = set() if visiting is None else set(visiting)
    if start in seen:
        return False
    seen.add(start)
    plugin = found[start]
    for dep in plugin.requires.plugins:
        if dep.optional:
            continue
        if dep.id == target:
            return True
        if dep.id in enabled_set and _depends_on_target(dep.id, target, enabled_set, found, selected, seen):
            return True
    for dep in plugin.requires.ports:
        if dep.optional:
            continue
        cands = [c for c in enabled_set if c in found and _provides_port(found[c], dep.port)]
        if dep.port in EXCLUSIVE_PORTS and dep.port in selected:
            sel = selected[dep.port]
            if sel == target:
                return True
            if sel in cands and _depends_on_target(sel, target, enabled_set, found, selected, seen):
                return True
        elif cands:
            # Removing `target` breaks this required port when no surviving provider remains unaffected.
            if all(
                c == target or _depends_on_target(c, target, enabled_set, found, selected, seen)
                for c in cands
            ):
                return True
    return False


def _viable_subset(
    enabled_set: set[str],
    found: dict[str, Plugin],
    selected: dict[str, str],
    config_valid: dict[str, bool],
) -> set[str]:
    """Statically viable subset of `enabled_set` (valid manifest & config, satisfied unambiguous
    required deps, and no active dependency cycles)."""
    viable = {
        pid for pid in enabled_set
        if pid in found and not found[pid].reasons and config_valid.get(pid, True)
    }

    def prune_required() -> None:
        outer_changed = True
        while outer_changed:
            outer_changed = False
            changed = True
            while changed:
                changed = False
                for pid in list(viable):
                    plugin = found[pid]
                    ok = True
                    for dep in plugin.requires.plugins:
                        if dep.optional:
                            continue
                        if dep.id not in viable:
                            ok = False
                            break
                        if dep.version and not semver_satisfies(found[dep.id].version, dep.version):
                            ok = False
                            break
                    if ok:
                        for dep in plugin.requires.ports:
                            if dep.optional:
                                continue
                            cands = [c for c in viable if _provides_port(found[c], dep.port)]
                            if dep.port in EXCLUSIVE_PORTS and dep.port in selected:
                                if selected[dep.port] not in cands:
                                    ok = False
                                    break
                            elif not cands:
                                ok = False
                                break
                    if not ok:
                        viable.remove(pid)
                        changed = True
            ambiguous_map: dict[str, list[tuple[str, list[str]]]] = {}
            for pid in list(viable):
                plugin = found[pid]
                ports_amb: list[tuple[str, list[str]]] = []
                for dep in plugin.requires.ports:
                    if dep.optional or dep.port not in EXCLUSIVE_PORTS or dep.port in selected:
                        continue
                    cands = [c for c in viable if _provides_port(found[c], dep.port)]
                    if len(cands) > 1:
                        ports_amb.append((dep.port, cands))
                if ports_amb:
                    ambiguous_map[pid] = ports_amb
            if ambiguous_map:
                # Prune confirmed root ambiguities first (>=2 candidates not themselves ambiguous)
                # so a broken/ambiguous alternative provider does not spuriously fail a consumer.
                to_prune = [
                    pid for pid, ports_amb in ambiguous_map.items()
                    if any(sum(1 for c in cands if c not in ambiguous_map) >= 2 for _p, cands in ports_amb)
                ]
                if not to_prune:
                    to_prune = list(ambiguous_map)
                for pid in to_prune:
                    viable.remove(pid)
                outer_changed = True

    while True:
        prune_required()
        if not viable:
            break
        deps_of: dict[str, list[str]] = {pid: [] for pid in viable}
        for pid in viable:
            plugin = found[pid]
            for dep in plugin.requires.plugins:
                if dep.id in viable and (not dep.version or semver_satisfies(found[dep.id].version, dep.version)):
                    if dep.id not in deps_of[pid]:
                        deps_of[pid].append(dep.id)
            for dep in plugin.requires.ports:
                cands = [c for c in viable if _provides_port(found[c], dep.port)]
                if dep.port in EXCLUSIVE_PORTS:
                    if dep.port in selected:
                        targets = [selected[dep.port]] if selected[dep.port] in cands else []
                    else:
                        targets = cands if len(cands) == 1 else []
                else:
                    targets = cands
                for t in targets:
                    if t not in deps_of[pid]:
                        deps_of[pid].append(t)
        sccs = _tarjan_sccs(sorted(viable), deps_of)
        cyclic = {
            pid for scc in sccs
            if len(scc) > 1 or (len(scc) == 1 and scc[0] in deps_of.get(scc[0], ()))
            for pid in scc
        }
        if not cyclic:
            break
        viable -= cyclic
    return viable


def _gate_required_exclusive_ports(
    gate_roots: list[str],
    viable_set: set[str],
    found: dict[str, Plugin],
    selected: dict[str, str],
) -> dict[str, str]:
    """Map each exclusive port directly or transitively required by a gate-bearing plugin
    in `gate_roots` to the first gate plugin ID requiring it."""
    ports: dict[str, str] = {}
    for gate_pid in gate_roots:
        if gate_pid not in found:
            continue
        scope = viable_set | {gate_pid}
        stack = [gate_pid]
        seen: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur in seen or cur not in scope or cur not in found:
                continue
            seen.add(cur)
            plugin = found[cur]
            for dep in plugin.requires.plugins:
                if not dep.optional and dep.id in scope and dep.id not in seen:
                    stack.append(dep.id)
            for dep in plugin.requires.ports:
                if dep.optional:
                    continue
                if dep.port in EXCLUSIVE_PORTS:
                    ports.setdefault(dep.port, gate_pid)
                cands = [c for c in scope if c in found and _provides_port(found[c], dep.port)]
                if dep.port in EXCLUSIVE_PORTS and dep.port in selected:
                    sel = selected[dep.port]
                    if sel in cands and sel not in seen:
                        stack.append(sel)
                else:
                    for c in cands:
                        if c not in seen:
                            stack.append(c)
    return ports


def _gate_blocker(
    pid: str,
    gate_roots: list[str],
    viable_set: set[str],
    found: dict[str, Plugin],
    selected: dict[str, str],
) -> str | None:
    """First enabled gate-bearing plugin that transitively requires `pid` over `viable_set`, or None."""
    for gate_pid in gate_roots:
        if _depends_on_target(gate_pid, pid, viable_set | {gate_pid}, found, selected):
            return gate_pid
    return None


def _tarjan_sccs(nodes: list[str], adj: dict[str, list[str]]) -> list[list[str]]:
    """Strongly connected components of `adj` restricted to `nodes` (Tarjan's algorithm)."""
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []
    node_set = set(nodes)

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, ()):
            if w not in node_set:
                continue
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(comp)

    for n in nodes:
        if n not in indices:
            strongconnect(n)
    return sccs


def _shortest_cycle_through(
    start: str,
    scc_set: set[str],
    deps_of: dict[str, list[str]],
    rank: dict[str, int],
) -> list[str]:
    """Shortest deterministic cycle path `start -> ... -> start` inside `scc_set`, rotated so
    the lowest-rank plugin in the cycle comes first."""
    q: deque[list[str]] = deque()
    seen: set[str] = set()
    for nxt in sorted((w for w in deps_of.get(start, ()) if w in scc_set), key=rank.__getitem__):
        if nxt == start:
            return [start, start]
        q.append([start, nxt])
        seen.add(nxt)
    while q:
        path = q.popleft()
        cur = path[-1]
        for nxt in sorted((w for w in deps_of.get(cur, ()) if w in scc_set), key=rank.__getitem__):
            if nxt == start:
                ring = path
                pivot = min(range(len(ring)), key=lambda i: rank[ring[i]])
                rotated = ring[pivot:] + ring[:pivot]
                return rotated + [rotated[0]]
            if nxt not in seen:
                seen.add(nxt)
                q.append(path + [nxt])
    return [start, start]


def _kahn_sort(nodes: list[str], load_adj: dict[str, list[str]], rank: dict[str, int]) -> list[str]:
    """Priority-queue Kahn's topological sort keyed by `plugins.enabled` position (`rank`)."""
    node_set = set(nodes)
    in_deg = {n: 0 for n in nodes}
    for u in nodes:
        for v in load_adj.get(u, ()):
            if v in node_set:
                in_deg[v] += 1
    ready = [(rank[n], n) for n in nodes if in_deg[n] == 0]
    heapq.heapify(ready)
    ordered: list[str] = []
    while ready:
        _r, u = heapq.heappop(ready)
        ordered.append(u)
        for v in load_adj.get(u, ()):
            if v in node_set:
                in_deg[v] -= 1
                if in_deg[v] == 0:
                    heapq.heappush(ready, (rank[v], v))
    return ordered


def _port_hint(port: str, res: Resolution) -> str:
    disabled_cands = sorted(
        cid for cid, p in res.plugins.items()
        if not p.enabled and not p.reasons and _provides_port(p, port)
    )
    broken_cands = [
        cid for cid in res.order
        if cid in res.plugins and res.plugins[cid].enabled and res.plugins[cid].reasons
        and _provides_port(res.plugins[cid], port)
    ]
    parts: list[str] = []
    if broken_cands:
        parts.append(f"enabled provider(s) failed: {', '.join(broken_cands)}")
    if disabled_cands:
        parts.append(f"available disabled provider(s): {', '.join(disabled_cands)}; add to plugins.enabled")
    return f" ({'; '.join(parts)})" if parts else ""


def _check_port_dep(
    port: str,
    active: set[str],
    res: Resolution,
    selected: dict[str, str],
    *,
    check_ambiguity: bool = True,
) -> tuple[list[str], str | None]:
    """Return `(resolved_provider_ids, error_reason)` for a port dependency against `active`."""
    active_cands = [
        cid for cid in res.order
        if cid in active and _provides_port(res.plugins[cid], port)
    ]
    if port in EXCLUSIVE_PORTS:
        if port in selected:
            sel = selected[port]
            if sel in active_cands:
                return [sel], None
            sel_plugin = res.plugins.get(sel)
            if sel_plugin is None:
                return [], f"requires port {port!r}, which selects {sel!r} (not installed in any known root)"
            if not sel_plugin.enabled:
                return [], (
                    f"requires port {port!r}, which selects {sel!r} "
                    f"(installed at {sel_plugin.path} but disabled; add {sel!r} to plugins.enabled)"
                )
            if not _provides_port(sel_plugin, port):
                return [], f"requires port {port!r}, which selects {sel!r} (does not provide {port!r})"
            why = sel_plugin.reasons[0] if sel_plugin.reasons else "cannot load"
            return [], f"requires port {port!r}, which selects {sel!r} (cannot load: {why})"
        if len(active_cands) == 1:
            return active_cands, None
        if len(active_cands) > 1:
            if not check_ambiguity:
                return active_cands, None
            return [], (
                f"requires port {port!r}, but multiple enabled plugins provide it "
                f"({', '.join(active_cands)}); select one in plugins.providers.{port}"
            )
        return [], f"requires port {port!r}, but no enabled plugin provides it{_port_hint(port, res)}"
    # Collect port
    if active_cands:
        return active_cands, None
    return [], f"requires port {port!r}, but no enabled plugin provides it{_port_hint(port, res)}"


def _check_plugin_dep(
    dep: PluginDep,
    active: set[str],
    res: Resolution,
) -> tuple[list[str], str | None]:
    """Return `(resolved_ids, error_reason)` for a plugin-ID dependency against `active`."""
    target = res.plugins.get(dep.id)
    if target is None:
        return [], f"requires plugin {dep.id!r}, which is not installed in any known root"
    if not target.enabled:
        return [], (
            f"requires plugin {dep.id!r}, which is installed at {target.path} "
            f"but disabled; add {dep.id!r} to plugins.enabled"
        )
    if dep.id not in active:
        why = target.reasons[0] if target.reasons else "cannot load"
        return [], f"requires plugin {dep.id!r}, which cannot load ({why})"
    if dep.version and not semver_satisfies(target.version, dep.version):
        return [], (
            f"requires plugin {dep.id!r} {dep.version}, "
            f"but installed version is {target.version}"
        )
    return [dep.id], None


def _propagate_required_failures(
    active: set[str],
    res: Resolution,
    selected: dict[str, str],
) -> None:
    """Fixed-point static validation of required plugin and port dependencies.

    Defers exclusive-port ambiguity checks until non-viable providers have been pruned so a
    broken alternative provider does not spuriously mark a port ambiguous.
    """
    outer_changed = True
    while outer_changed:
        outer_changed = False
        changed = True
        while changed:
            changed = False
            for pid in [p for p in res.order if p in active]:
                plugin = res.plugins[pid]
                errs: list[str] = []
                for pdep in plugin.requires.plugins:
                    if pdep.optional:
                        continue
                    _ids, err = _check_plugin_dep(pdep, active, res)
                    if err:
                        errs.append(err)
                for port_dep in plugin.requires.ports:
                    if port_dep.optional:
                        continue
                    _ids, err = _check_port_dep(port_dep.port, active, res, selected, check_ambiguity=False)
                    if err:
                        errs.append(err)
                if errs:
                    for err in errs:
                        plugin.reasons.append(err)
                        res.problems.append(f"{pid}: {err}")
                    active.remove(pid)
                    changed = True
        ambiguous_map: dict[str, list[tuple[str, list[str], str]]] = {}
        for pid in [p for p in res.order if p in active]:
            plugin = res.plugins[pid]
            ports_amb: list[tuple[str, list[str], str]] = []
            for port_dep in plugin.requires.ports:
                if port_dep.optional or port_dep.port not in EXCLUSIVE_PORTS or port_dep.port in selected:
                    continue
                cands = [c for c in res.order if c in active and _provides_port(res.plugins[c], port_dep.port)]
                if len(cands) > 1:
                    _ids, err = _check_port_dep(port_dep.port, active, res, selected, check_ambiguity=True)
                    if err:
                        ports_amb.append((port_dep.port, cands, err))
            if ports_amb:
                ambiguous_map[pid] = ports_amb
        if ambiguous_map:
            to_prune = [
                pid for pid in res.order
                if pid in ambiguous_map and any(
                    sum(1 for c in cands if c not in ambiguous_map) >= 2
                    for _p, cands, _e in ambiguous_map[pid]
                )
            ]
            if not to_prune:
                to_prune = [pid for pid in res.order if pid in ambiguous_map]
            for pid in to_prune:
                plugin = res.plugins[pid]
                for _p, _cands, err in ambiguous_map[pid]:
                    plugin.reasons.append(err)
                    res.problems.append(f"{pid}: {err}")
                active.remove(pid)
            outer_changed = True


def _build_active_graph(
    active: set[str],
    res: Resolution,
    selected: dict[str, str],
) -> tuple[
    dict[str, list[str]],
    dict[str, list[str]],
    dict[str, list[tuple[str, bool, list[str], str]]],
    dict[str, list[str]],
    dict[str, dict[str, list[str]]],
]:
    """Build load-order adjacency (`dep -> pid`), dependency adjacency (`pid -> dep`),
    runtime dep groups, optional degradation reasons, and `resolved_deps` for `active`."""
    nodes = [pid for pid in res.order if pid in active]
    load_adj: dict[str, list[str]] = {pid: [] for pid in nodes}
    deps_of: dict[str, list[str]] = {pid: [] for pid in nodes}
    dep_groups: dict[str, list[tuple[str, bool, list[str], str]]] = {pid: [] for pid in nodes}
    degraded: dict[str, list[str]] = {pid: [] for pid in nodes}
    resolved_map: dict[str, dict[str, list[str]]] = {pid: {} for pid in nodes}

    def add_edge(dep_pid: str, pid: str) -> None:
        if pid not in load_adj[dep_pid]:
            load_adj[dep_pid].append(pid)
        if dep_pid not in deps_of[pid]:
            deps_of[pid].append(dep_pid)

    for pid in nodes:
        plugin = res.plugins[pid]
        for pdep in plugin.requires.plugins:
            key = f"plugin:{pdep.id}"
            ids, err = _check_plugin_dep(pdep, active, res)
            if ids:
                resolved_map[pid][key] = ids
                dep_groups[pid].append((key, pdep.optional, ids, "plugin"))
                add_edge(ids[0], pid)
            else:
                resolved_map[pid][key] = []
                if pdep.optional and err:
                    degraded[pid].append(f"optional {err}")
        for port_dep in plugin.requires.ports:
            key = f"port:{port_dep.port}"
            kind = "exclusive_port" if port_dep.port in EXCLUSIVE_PORTS else "collect_port"
            ids, err = _check_port_dep(port_dep.port, active, res, selected)
            if ids:
                resolved_map[pid][key] = ids
                dep_groups[pid].append((key, port_dep.optional, ids, kind))
                for dep_pid in ids:
                    add_edge(dep_pid, pid)
            else:
                resolved_map[pid][key] = []
                if port_dep.optional and err:
                    degraded[pid].append(f"optional {err}")

    return load_adj, deps_of, dep_groups, degraded, resolved_map


def _resolve_dependencies(res: Resolution, selected: dict[str, str]) -> None:
    """Validate static dependencies, reject cycles with exact paths, and compute `res.load_order`."""
    active = {
        pid for pid in res.order
        if pid in res.plugins and res.plugins[pid].enabled and not res.plugins[pid].reasons
    }
    rank = {pid: idx for idx, pid in enumerate(res.order)}

    _propagate_required_failures(active, res, selected)
    load_adj, deps_of, dep_groups, degraded, resolved_map = _build_active_graph(active, res, selected)
    nodes = [pid for pid in res.order if pid in active]
    ordered = _kahn_sort(nodes, load_adj, rank)

    while len(ordered) < len(nodes):
        # Detect all active cycles (including secondary cycles revealed after pruning earlier ones
        # and cycles traversing optional edges) via Tarjan SCC.
        ordered_set = set(ordered)
        remaining = [pid for pid in nodes if pid not in ordered_set]
        sccs = _tarjan_sccs(remaining, deps_of)
        cyclic_nodes: set[str] = set()
        for scc in sccs:
            if len(scc) > 1 or (len(scc) == 1 and scc[0] in deps_of.get(scc[0], ())):
                scc_set = set(scc)
                for pid in sorted(scc, key=rank.__getitem__):
                    cycle = _shortest_cycle_through(pid, scc_set, deps_of, rank)
                    why = f"dependency cycle: {' -> '.join(cycle)}"
                    res.plugins[pid].reasons.append(why)
                    res.problems.append(f"{pid}: {why}")
                    cyclic_nodes.add(pid)
        if not cyclic_nodes:
            break
        active -= cyclic_nodes
        # Cascade failure to plugins with required deps on cyclic nodes; optional dependents degrade.
        _propagate_required_failures(active, res, selected)
        load_adj, deps_of, dep_groups, degraded, resolved_map = _build_active_graph(active, res, selected)
        nodes = [pid for pid in res.order if pid in active]
        ordered = _kahn_sort(nodes, load_adj, rank)

    res.load_order = ordered
    res._dep_groups = dep_groups
    for idx, pid in enumerate(ordered, start=1):
        plugin = res.plugins[pid]
        plugin.load_position = idx
        plugin.resolved_deps = resolved_map.get(pid, {})
        for msg in degraded.get(pid, ()):
            plugin.degraded_reasons.append(msg)
            res.warnings.append(f"{pid}: {msg}")


def resolve(roots: list[tuple[str, Path]], layers: list[Layer]) -> Resolution:
    """Everything known about the plugins under these layers. Imports no plugin code."""
    found, problems = discover(roots)
    res = Resolution(plugins=found, problems=problems)
    ordered = sorted(layers, key=lambda x: _ORDER.index(x.kind))
    sections = [(layer, _section(layer, res.problems)) for layer in ordered]
    project_enabled_order: list[str] = []
    project_disabled: set[str] = set()
    project_selected: dict[str, str] = {}
    non_project_enabled: list[tuple[Layer, str]] = []
    non_project_disabled: list[tuple[Layer, str]] = []
    non_project_providers: list[tuple[Layer, str, str]] = []
    for layer, section in sections:
        for pid in section.get("enabled", []):
            if pid not in res.order:
                res.order.append(pid)
                if layer.kind == PROJECT:
                    project_enabled_order.append(pid)
                else:
                    non_project_enabled.append((layer, pid))
            elif layer.kind == PROJECT and pid not in project_enabled_order:
                project_enabled_order.append(pid)
        for pid in section.get("disabled", []):
            if layer.kind == PROJECT:
                project_disabled.add(pid)
            else:
                non_project_disabled.append((layer, pid))
        for port, pid in section.get("providers", {}).items():
            if port not in EXCLUSIVE_PORTS or not isinstance(pid, str):
                res.problems.append(f"{layer.label}: plugins.providers.{port}: only "
                                    f"{', '.join(EXCLUSIVE_PORTS)} are selected, by plugin id")
            elif layer.kind == PROJECT:
                project_selected[port] = pid
            else:
                non_project_providers.append((layer, port, pid))
        for pid in section.get("config", {}):
            if pid not in found:
                res.problems.append(f"{layer.label}: plugins.config names unknown plugin {pid!r}")

    # Enforce gate security invariant (D-9e917fe7 Q4, D-3c54d6d4): PERSON/MACHINE may not bypass
    # a gate-bearing plugin by (a) overriding plugins.providers.<port> to a non-viable target,
    # (b) disabling the gate plugin, a transitive required dep, or the sole/selected viable
    # provider of a required port, or (c) adding an extra provider via plugins.enabled that makes
    # an unambiguous PROJECT-established gate-required exclusive port ambiguous.
    disabled: set[str] = set(project_disabled)
    currently_enabled = {pid for pid in res.order if pid in found and pid not in project_disabled}
    gate_roots = [pid for pid in res.order if pid in currently_enabled and found[pid].gates]
    config_valid: dict[str, bool] = {}
    computed_configs: dict[str, tuple[dict, list[str], list[str], list[str]]] = {}
    for pid in currently_enabled:
        plugin = found[pid]
        if plugin.reasons:
            config_valid[pid] = False
        else:
            computed = _compute_config(plugin, sections)
            computed_configs[pid] = computed
            config_valid[pid] = not computed[3]

    # Snapshot PROJECT-established unambiguous providers of gate-required exclusive ports using
    # PROJECT-only config validation so non-PROJECT config cannot make dormant providers appear viable.
    project_sections = [(lyr, sec) for lyr, sec in sections if lyr.kind == PROJECT]
    proj_enabled = {pid for pid in project_enabled_order if pid in found and pid not in project_disabled}
    proj_gate_roots = [pid for pid in project_enabled_order if pid in proj_enabled and found[pid].gates]
    proj_config_valid: dict[str, bool] = {}
    for pid in proj_enabled:
        plugin = found[pid]
        if plugin.reasons:
            proj_config_valid[pid] = False
        else:
            proj_config_valid[pid] = not _compute_config(plugin, project_sections)[3]
    proj_viable = _viable_subset(proj_enabled, found, project_selected, proj_config_valid)
    proj_gate_ports = _gate_required_exclusive_ports(proj_gate_roots, proj_viable, found, project_selected)
    proj_port_provider: dict[str, str] = {}
    for port in proj_gate_ports:
        cands = [c for c in project_enabled_order if c in proj_viable and _provides_port(found[c], port)]
        if port in project_selected and project_selected[port] in cands:
            proj_port_provider[port] = project_selected[port]
        elif port not in project_selected and len(cands) == 1:
            proj_port_provider[port] = cands[0]

    # Step 1: Apply non-PROJECT plugins.providers overrides, rejecting non-viable targets for
    # exclusive ports required by enabled gate-bearing plugins (merging proj_gate_ports so an
    # ambiguous current state cannot hide a protected port).
    selected: dict[str, str] = dict(project_selected)
    for layer, port, target_pid in non_project_providers:
        viable_now = _viable_subset(currently_enabled, found, selected, config_valid)
        protected_ports = {
            **proj_gate_ports,
            **_gate_required_exclusive_ports(gate_roots, viable_now, found, selected),
        }
        if port in protected_ports:
            cand_selected = {**selected, port: target_pid}
            viable_cand = _viable_subset(currently_enabled, found, cand_selected, config_valid)
            if target_pid not in viable_cand or not _provides_port(found[target_pid], port):
                gate_pid = protected_ports[port]
                res.problems.append(
                    f"{layer.label}: plugins.providers.{port}: {target_pid!r} is not a viable "
                    f"enabled provider of {port!r} required by gate-bearing plugin {gate_pid}; ignored"
                )
                continue
        selected[port] = target_pid

    # Step 2: Before evaluating non-PROJECT disables, prevent non-PROJECT enabled/config changes
    # from turning an unambiguous PROJECT-established gate-required exclusive port ambiguous
    # (looped to fixed point for multi-hop exclusive-port chains).
    while True:
        restored = False
        viable_pre = _viable_subset(currently_enabled, found, selected, config_valid)
        for port, gate_pid in proj_gate_ports.items():
            if port in selected or port not in proj_port_provider:
                continue
            proj_prov = proj_port_provider[port]
            cands = [c for c in res.order if c in viable_pre and _provides_port(found[c], port)]
            if len(cands) > 1 and proj_prov in cands:
                selected[port] = proj_prov
                restored = True
                extras = [(lyr, pid) for lyr, pid in non_project_enabled if pid in cands and pid != proj_prov]
                if extras:
                    for lyr, pid in extras:
                        res.problems.append(
                            f"{lyr.label}: enabling {pid} would make port {port!r} (required by "
                            f"gate-bearing plugin {gate_pid}) ambiguous; keeping project provider {proj_prov!r}"
                        )
                else:
                    alts = [c for c in cands if c != proj_prov]
                    res.problems.append(
                        f"plugins.providers.{port}: newly viable alternative provider(s) {', '.join(alts)} "
                        f"would make port {port!r} (required by gate-bearing plugin {gate_pid}) ambiguous; "
                        f"keeping project provider {proj_prov!r}"
                    )
        if not restored:
            break

    # Step 3: Apply deduplicated non-PROJECT disables, protecting gate plugins, their transitive
    # required dependencies, sole/selected viable port providers, and any gate plugin that would
    # drop out of the ambiguity-aware viable subset after the disable.
    seen_non_project: set[str] = set()
    for layer, pid in non_project_disabled:
        if pid in seen_non_project:
            continue
        seen_non_project.add(pid)
        plugin = found.get(pid)
        if plugin is not None and plugin.gates:
            res.problems.append(f"{layer.label}: {pid} declares gates, so only the project "
                                "layer may disable it; ignored")
            continue
        if pid in currently_enabled:
            viable_before = _viable_subset(currently_enabled, found, selected, config_valid)
            blocker = _gate_blocker(pid, gate_roots, viable_before, found, selected)
            if blocker is None:
                viable_after_disable = _viable_subset(
                    currently_enabled - {pid}, found, selected, config_valid
                )
                for gate_pid in gate_roots:
                    if gate_pid in viable_before and gate_pid not in viable_after_disable:
                        blocker = gate_pid
                        break
            if blocker is not None:
                res.problems.append(
                    f"{layer.label}: {pid} is required by gate-bearing plugin {blocker}, "
                    "so only the project layer may disable it; ignored"
                )
                continue
            currently_enabled.discard(pid)
        disabled.add(pid)

    for pid in res.order:
        if pid not in found:
            res.problems.append(f"{pid}: enabled, but no plugin with this id is in a known root")
    for pid, plugin in found.items():
        if pid in res.order:
            plugin.position = res.order.index(pid) + 1
        plugin.enabled = pid in res.order and pid not in disabled
        _configure(plugin, sections, res.problems, computed=computed_configs.get(pid))
    res.providers = {port: [] for port in PORTS}
    for port, pid in selected.items():
        res.providers[port] = [(pid, None)]  # the choice; `load` replaces it with the object
    _resolve_dependencies(res, selected)
    return res


def _compute_config(
    plugin: Plugin, sections: list[tuple[Layer, dict]]
) -> tuple[dict, list[str], list[str], list[str]]:
    """Pure merge and validation of `plugin`'s config across `sections` without mutating `plugin`."""
    config = _initial(plugin.schema)
    config_layers: list[str] = []
    layer_problems: list[str] = []
    for layer, section in sections:
        values = section.get("config", {}).get(plugin.id)
        if layer.kind == AUTOPILOT:
            explicit = values.get("gates") if isinstance(values, dict) else None
            legacy = {g: "observe" for g in layer.auto_pass if g in plugin.gates}
            if values is not None and (not isinstance(values, dict) or set(values) - {"gates"}):
                layer_problems.append(f"{layer.label}: {plugin.id}: only gates are read here")
            if explicit is not None and not isinstance(explicit, dict):
                layer_problems.append(f"{layer.label}: {plugin.id}: gates must be an object")
                explicit = None
            gates = {**legacy, **(explicit or {})}
            values = {"gates": gates} if gates else None
        if values is None:
            continue
        if not isinstance(values, dict):
            layer_problems.append(f"{layer.label}: plugins.config.{plugin.id} must be an object")
            continue
        rejected: list[str] = []
        _apply(plugin.schema, config, values, layer.kind, "", rejected)
        layer_problems += [f"{layer.label}: {plugin.id}: {r}" for r in rejected]
        config_layers.append(f"{layer.kind} ({layer.label})")
    validation_errors = validate(plugin.schema or {"type": "object"}, config)
    return config, config_layers, layer_problems, validation_errors


def _configure(
    plugin: Plugin,
    sections: list[tuple[Layer, dict]],
    problems: list[str],
    *,
    computed: tuple[dict, list[str], list[str], list[str]] | None = None,
) -> None:
    if plugin.reasons:
        return  # the schema may be missing or unusable
    config, config_layers, layer_problems, validation_errors = (
        computed if computed is not None else _compute_config(plugin, sections)
    )
    problems.extend(layer_problems)
    plugin.config_layers.extend(config_layers)
    plugin.config = config
    # Only an enabled plugin has to be configured completely.
    if plugin.enabled:
        for error in validation_errors:
            plugin.reasons.append(f"config {error}")
            problems.append(f"{plugin.id}: config {error}")


# --- loading ----------------------------------------------------------------------

def _resolve_impl(plugin: Plugin, impl: str) -> Any:
    """`pkg.mod:attr` from the plugin's directory, under a package name of its own so that two
    plugins with the same module names do not meet. Plugin code imports its siblings relatively."""
    digest = hashlib.sha256(str(plugin.path.resolve()).encode()).hexdigest()[:12]
    name = f"_loome_plugin_{digest}"
    if name not in sys.modules:
        package = types.ModuleType(name)
        package.__path__ = [str(plugin.path)]
        sys.modules[name] = package
    return pkgutil.resolve_name(f"{name}.{impl}")


def load(roots: list[tuple[str, Path]], layers: list[Layer]) -> Resolution:
    """`resolve`, then import what each enabled plugin provides, in topological `load_order`
    (breaking ties by `plugins.enabled` order). A plugin that fails is left out as a whole and
    cascades failure to required dependents; optional dependents still load and record
    `degraded_reasons`."""
    res = resolve(roots, layers)
    chosen = {port: objs[0][0] for port, objs in res.providers.items() if objs}
    res.providers = {port: [] for port in PORTS}
    offered: dict[str, list[tuple[str, Any]]] = {port: [] for port in PORTS}
    wrote = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # `plugins list` and `doctor` write nothing
    try:
        importlib.invalidate_caches()
        for pid in res.load_order:
            plugin = res.plugins.get(pid)
            if plugin is None or not plugin.enabled or plugin.reasons:
                continue
            cascade_errs: list[str] = []
            for req_key, is_opt, provider_ids, kind in res._dep_groups.get(pid, ()):
                live = [dp for dp in provider_ids if res.plugins[dp].loaded]
                dead = [dp for dp in provider_ids if not res.plugins[dp].loaded]
                if not dead:
                    continue
                plugin.resolved_deps[req_key] = live
                label = req_key.replace(":", " ", 1)
                if not is_opt:
                    if not live:
                        cascade_errs.append(
                            f"required {label} ({', '.join(dead)}) failed to load"
                        )
                    elif kind == "collect_port":
                        msg = f"required {label}: provider(s) {', '.join(dead)} failed to load"
                        plugin.degraded_reasons.append(msg)
                        res.warnings.append(f"{pid}: {msg}")
                else:
                    msg = f"optional {label} ({', '.join(dead)}) failed to load"
                    plugin.degraded_reasons.append(msg)
                    res.warnings.append(f"{pid}: {msg}")
            if cascade_errs:
                for why in cascade_errs:
                    plugin.reasons.append(why)
                    res.problems.append(f"{pid}: {why}")
                continue
            try:
                hooks, ports = [], []
                for entry in plugin.provides:
                    if "point" in entry:
                        hooks.append((entry["point"], _resolve_impl(plugin, entry["impl"])))
                    elif "provider" in entry:
                        ports.append((entry["provider"], _resolve_impl(plugin, entry["impl"])))
                res.registry.register(pid, hooks)
            except (Exception, SystemExit) as exc:  # noqa: BLE001 - one broken plugin hides no other
                why = f"cannot load: {type(exc).__name__}: {exc}"
                plugin.reasons.append(why)
                res.problems.append(f"{pid}: {why}")
                continue
            plugin.loaded = True
            for port, obj in ports:
                offered[port].append((pid, obj))
    finally:
        sys.dont_write_bytecode = wrote
    for port, found in offered.items():
        if port not in EXCLUSIVE_PORTS:
            res.providers[port] = found
            continue
        want = chosen.get(port)
        if want is not None:
            res.providers[port] = [(p, o) for p, o in found if p == want]
            if not res.providers[port]:
                res.problems.append(f"providers.{port}: {want!r} is selected but no loaded plugin "
                                    "of that id provides it")
        elif len(found) == 1:
            res.providers[port] = found
        elif found:
            res.problems.append(f"providers.{port}: {', '.join(p for p, _ in found)} all provide it; "
                                "select one in plugins.providers")
    return res
