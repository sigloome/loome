"""Plugin extension points and their registry (standard library only).

pluggy-style semantics without pluggy (docs/design/plugin-contract.md §3): each point is declared
once here with its argument names, calling style and failure policy; implementations run in the
order they were registered, which is topological `load_order` with `plugins.enabled` tie-breaking.
"""

from __future__ import annotations

import copy
import dataclasses
import inspect
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

# The plugin API version `requires_core` is checked against. Adding a point or an optional
# argument keeps it; removing or changing one raises it.
PLUGIN_API = 1

log = logging.getLogger("loome.plugins")

# Calling styles: APPROVE (all run, any deny wins), COLLECT (a list of results), CHAIN (each
# implementation gets the previous value). Failure policies: BLOCK stops the run, SKIP goes on.
APPROVE, COLLECT, CHAIN = "approve", "collect", "chain"
BLOCK, SKIP = "block", "skip"


@dataclass(frozen=True)
class HookSpec:
    name: str
    args: tuple[str, ...]
    style: str
    on_error: str
    chained: str = ""  # CHAIN: the argument each implementation transforms


POINTS: dict[str, HookSpec] = {s.name: s for s in (
    HookSpec("authorize", ("ctx",), APPROVE, BLOCK),
    HookSpec("route_options", ("ctx",), COLLECT, SKIP),
    HookSpec("prepare", ("ctx",), COLLECT, BLOCK),
    HookSpec("runner_request", ("ctx", "request"), CHAIN, BLOCK, "request"),
    HookSpec("after_run", ("ctx", "result"), COLLECT, SKIP),
    HookSpec("polish", ("ctx", "draft"), CHAIN, SKIP, "draft"),
    HookSpec("record", ("ctx",), COLLECT, SKIP),
)}

# Ports a plugin may provide. An exclusive port has one active provider per run.
EXCLUSIVE_PORTS = ("channel", "runner", "orchestration", "sysmon", "scheduling")
COLLECT_PORTS = ("intake_source", "transcripts", "quota_reader", "scheduled_task", "wait_poller")
PORTS = EXCLUSIVE_PORTS + COLLECT_PORTS

# What `runner_request` may extend. Every other field of the request must come back unchanged.
_ADD_SEQUENCES = ("tools", "allowed_tools", "plugin_dirs", "add_dirs", "read_only_dirs", "setting_sources")
_ADD_MAPPINGS = ("settings", "mcp_config", "extra_env")


class PluginBlocked(RuntimeError):
    """A plugin failed at a point whose policy stops the run (`code` is read by the workflow)."""

    code = "plugin_blocked"
    retryable = False

    def __init__(self, plugin: str, point: str, why: str) -> None:
        super().__init__(f"plugin {plugin} failed at {point}: {why}")
        self.plugin = plugin
        self.point = point


@dataclass
class HookResult:
    value: Any = None  # APPROVE: bool; COLLECT: [(plugin, result)]; CHAIN: the final value
    errors: list[tuple[str, str]] = field(default_factory=list)  # (plugin, why), already logged
    denied_by: list[str] = field(default_factory=list)  # APPROVE only


def _accepted_args(spec: HookSpec, impl: Callable) -> tuple[str, ...]:
    """The point's arguments `impl` takes; ValueError when it needs one the point does not pass."""
    if not callable(impl):
        raise ValueError(f"{spec.name}: implementation is not callable")
    if inspect.iscoroutinefunction(impl):
        raise ValueError(f"{spec.name}: implementation must not be async")
    taken = []
    for p in inspect.signature(impl).parameters.values():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        if p.kind != p.POSITIONAL_ONLY and p.name in spec.args:
            taken.append(p.name)
        elif p.default is p.empty:
            raise ValueError(f"{spec.name}: argument {p.name!r} is not one of the point's "
                             f"({', '.join(spec.args)})")
    return tuple(taken)


def _keeps(old: Any, new: Any) -> bool:
    """Whether `new` still holds everything in `old` (mappings and sequences may grow)."""
    if old is None:
        return True
    if isinstance(old, dict):
        return isinstance(new, dict) and all(k in new and _keeps(v, new[k]) for k, v in old.items())
    if isinstance(old, (list, tuple)):
        return isinstance(new, (list, tuple)) and all(item in new for item in old)
    return type(new) is type(old) and new == old


def _check_additive(old: Any, new: Any) -> None:
    if type(new) is not type(old) or not dataclasses.is_dataclass(old):
        raise ValueError("must return a request of the same type")
    for f in dataclasses.fields(old):
        a, b = getattr(old, f.name), getattr(new, f.name)
        if f.name in _ADD_SEQUENCES or f.name in _ADD_MAPPINGS:
            ok = _keeps(a, b)
        elif f.name == "system_prompt":
            ok = isinstance(b, str) and a in b
        else:
            ok = type(a) is type(b) and a == b
        if not ok:
            raise ValueError(f"may only add to the request; it changed {f.name!r}")


class Registry:
    def __init__(self) -> None:
        self._impls: dict[str, list[tuple[str, Callable, tuple[str, ...]]]] = {n: [] for n in POINTS}

    def register(self, plugin: str, hooks: list[tuple[str, Callable]]) -> None:
        """Add one plugin's implementations, all or none (ValueError names the mismatch)."""
        checked = []
        for point, impl in hooks:
            spec = POINTS.get(point)
            if spec is None:
                raise ValueError(f"unknown extension point {point!r}")
            checked.append((point, impl, _accepted_args(spec, impl)))
        for point, impl, taken in checked:
            self._impls[point].append((plugin, impl, taken))

    def implementations(self, point: str) -> list[str]:
        return [plugin for plugin, _impl, _taken in self._impls[point]]

    def call(self, point: str, **kwargs: Any) -> HookResult:
        spec = POINTS[point]
        if set(kwargs) != set(spec.args):
            raise TypeError(f"{point} takes exactly: {', '.join(spec.args)}")
        out = HookResult(value={APPROVE: True, COLLECT: []}.get(spec.style, kwargs.get(spec.chained)))
        for plugin, impl, taken in self._impls[point]:
            args = {n: kwargs[n] for n in taken}
            if spec.style == CHAIN and spec.chained in args:
                args[spec.chained] = copy.deepcopy(out.value)  # in-place edits do not count
            try:
                got = impl(**args)
                if spec.style == CHAIN and got is not None:
                    if point == "runner_request":
                        _check_additive(out.value, got)
                    elif not isinstance(got, type(out.value)):
                        raise ValueError(f"returned {type(got).__name__}")
            except Exception as exc:  # noqa: BLE001 - the point's policy decides
                why = f"{type(exc).__name__}: {exc}"
                log.warning("plugin %s failed at %s: %s", plugin, point, why)
                out.errors.append((plugin, why))
                if spec.style == APPROVE:  # block means deny; the others still run
                    out.value = False
                    out.denied_by.append(plugin)
                elif spec.on_error == BLOCK:
                    raise PluginBlocked(plugin, point, why) from exc
                continue
            if spec.style == APPROVE:
                if got is not True:  # fail closed: only an explicit True approves
                    out.value = False
                    out.denied_by.append(plugin)
            elif got is not None:
                if spec.style == COLLECT:
                    out.value.append((plugin, got))
                else:
                    out.value = got
        return out
