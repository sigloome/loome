"""Host-neutral resolver for the configured orchestration backend (`D-1f62f793`).

Follows `docs/design/plugin-contract.md` §3-§4: selects the active `"orchestration"`
exclusive port provider via `plugins.providers.orchestration` (from `core/workflow/plugins.py`),
falling back to `LocalOrchestrationExecutor` when no external provider is configured or when
`"local"` is selected. Contains no hardcoded host or tool names.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from core.workflow import plugins

from .local import LocalOrchestrationExecutor
from .port import OrchestrationError, OrchestrationExecutor


def _selected_from_layers(plugin_layers: Sequence[plugins.Layer] | None) -> str | None:
    if not plugin_layers:
        return None
    ordered = sorted(
        plugin_layers,
        key=lambda x: plugins._ORDER.index(x.kind) if x.kind in plugins._ORDER else 99,
    )
    selected: str | None = None
    for layer in ordered:
        if layer.kind == plugins.AUTOPILOT or not isinstance(layer.plugins, dict):
            continue
        providers = layer.plugins.get("providers")
        if isinstance(providers, dict) and "orchestration" in providers:
            val = providers["orchestration"]
            if not isinstance(val, str) or not val.strip():
                raise OrchestrationError(
                    f"{layer.label}: invalid plugins.providers.orchestration {val!r}; "
                    "must be a non-empty string",
                    code="invalid_orchestration_config",
                    detail={"orchestration": val, "layer": layer.label},
                )
            selected = val.strip()
    return selected


def _enabled_orchestration_plugins(res: Any) -> list[str]:
    plugin_map = getattr(res, "plugins", {}) or {}
    out: list[str] = []
    for pid, plugin in plugin_map.items():
        if not getattr(plugin, "enabled", False) or getattr(plugin, "reasons", ()):
            continue
        if any(
            isinstance(entry, dict) and entry.get("provider") == "orchestration"
            for entry in (getattr(plugin, "provides", ()) or ())
        ):
            out.append(pid)
    return out


def _extract_selected_from_problems(problems: Sequence[str]) -> str | None:
    for prob in problems:
        if prob.startswith("providers.orchestration: '"):
            rest = prob[len("providers.orchestration: '"):]
            return rest.split("'", 1)[0]
    return None


def resolve_backend_id(
    plugins_resolution: Any | None = None,
    *,
    plugin_roots: Sequence[tuple[str, Path]] | None = None,
    plugin_layers: Sequence[plugins.Layer] | None = None,
) -> str:
    """Return the active orchestration backend id from plugin config (defaults to `'local'`)."""
    explicit = _selected_from_layers(plugin_layers)
    res = plugins_resolution
    if res is None and (plugin_roots is not None or plugin_layers is not None):
        res = plugins.resolve(list(plugin_roots or ()), list(plugin_layers or ()))
    if res is None:
        return explicit or "local"

    problems = list(getattr(res, "problems", ()) or ())
    for prob in problems:
        if ": plugins.providers.orchestration:" in prob:
            raise OrchestrationError(
                prob,
                code="invalid_orchestration_config",
                detail={"problems": problems},
            )

    if explicit is not None:
        return explicit

    providers = (getattr(res, "providers", {}) or {}).get("orchestration") or []
    if providers:
        pid = providers[0][0]
        if not isinstance(pid, str) or not pid.strip():
            raise OrchestrationError(
                f"invalid orchestration provider id {pid!r}",
                code="invalid_orchestration_config",
                detail={"orchestration": pid},
            )
        return pid.strip()

    prob_id = _extract_selected_from_problems(problems)
    if prob_id is not None:
        if not prob_id.strip():
            raise OrchestrationError(
                "invalid blank orchestration provider id",
                code="invalid_orchestration_config",
                detail={"orchestration": prob_id, "problems": problems},
            )
        return prob_id.strip()

    candidates = _enabled_orchestration_plugins(res)
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise OrchestrationError(
            f"multiple orchestration plugins enabled ({', '.join(candidates)}); "
            "select one in plugins.providers.orchestration",
            code="orchestration_provider_not_selected",
            detail={"candidates": candidates, "problems": problems},
        )
    return "local"


def _instantiate_local(
    state_root: Path | str | None,
    local_kwargs: Mapping[str, Any] | None,
    extra: Mapping[str, Any],
) -> LocalOrchestrationExecutor:
    lkw = dict(local_kwargs) if local_kwargs else {}
    overlap = sorted(set(lkw) & set(extra))
    if overlap:
        raise OrchestrationError(
            f"conflicting local orchestration kwargs: {', '.join(overlap)}",
            code="invalid_orchestration_config",
            detail={"keys": overlap},
        )
    lkw.update(extra)
    try:
        return LocalOrchestrationExecutor(state_root=state_root, **lkw)
    except (TypeError, ValueError) as exc:
        raise OrchestrationError(
            f"invalid local orchestration arguments: {exc}",
            code="invalid_orchestration_config",
        ) from exc


def _has_orchestration_provider(plugin: Any) -> bool:
    return any(
        isinstance(entry, dict) and entry.get("provider") == "orchestration"
        for entry in (getattr(plugin, "provides", ()) or ())
    )


def _raise_provider_problem(
    res: Any,
    problems: list[str],
    selected_id: str | None,
) -> None:
    plugin_map = getattr(res, "plugins", {}) or {}
    orch_problems = [p for p in problems if p.startswith("providers.orchestration:")]
    if selected_id and selected_id != "local":
        plugin = plugin_map.get(selected_id)
        if plugin is None:
            raise OrchestrationError(
                f"orchestration backend plugin {selected_id!r} was not found",
                code="orchestration_plugin_not_found",
                detail={"backend": selected_id, "problems": problems},
            )
        if not getattr(plugin, "enabled", False):
            raise OrchestrationError(
                f"orchestration backend plugin {selected_id!r} is disabled",
                code="orchestration_plugin_disabled",
                detail={"backend": selected_id, "reasons": list(getattr(plugin, "reasons", ()))},
            )
        reasons = list(getattr(plugin, "reasons", ()))
        if reasons or not getattr(plugin, "loaded", False):
            why = "; ".join(reasons) if reasons else "failed to load"
            raise OrchestrationError(
                f"orchestration backend plugin {selected_id!r} failed to load: {why}",
                code="orchestration_plugin_load_failed",
                detail={"backend": selected_id, "reasons": reasons, "problems": problems},
            )
        if not _has_orchestration_provider(plugin):
            raise OrchestrationError(
                f"plugin {selected_id!r} does not declare an 'orchestration' provider",
                code="orchestration_invalid_provider",
                detail={"backend": selected_id, "problems": problems},
            )
    elif selected_id == "local" and "local" in plugin_map:
        plugin = plugin_map["local"]
        if not getattr(plugin, "enabled", False):
            raise OrchestrationError(
                "orchestration backend plugin 'local' is disabled",
                code="orchestration_plugin_disabled",
                detail={"backend": "local", "reasons": list(getattr(plugin, "reasons", ()))},
            )
        reasons = list(getattr(plugin, "reasons", ()))
        if reasons or not getattr(plugin, "loaded", False):
            why = "; ".join(reasons) if reasons else "failed to load"
            raise OrchestrationError(
                f"orchestration backend plugin 'local' failed to load: {why}",
                code="orchestration_plugin_load_failed",
                detail={"backend": "local", "reasons": reasons, "problems": problems},
            )
        if not _has_orchestration_provider(plugin):
            raise OrchestrationError(
                "plugin 'local' does not declare an 'orchestration' provider",
                code="orchestration_invalid_provider",
                detail={"backend": "local", "problems": problems},
            )
    if orch_problems:
        raise OrchestrationError(
            orch_problems[0],
            code="orchestration_provider_not_selected",
            detail={"backend": selected_id, "problems": problems},
        )
    raise OrchestrationError(
        f"orchestration backend {selected_id or 'unknown'!r} did not provide an 'orchestration' executor",
        code="orchestration_invalid_provider",
        detail={"backend": selected_id, "problems": problems},
    )


def resolve_executor(
    plugins_resolution: Any | None = None,
    *,
    state_root: Path | str | None = None,
    plugin_roots: Sequence[tuple[str, Path]] | None = None,
    plugin_layers: Sequence[plugins.Layer] | None = None,
    executor_kwargs: Mapping[str, Any] | None = None,
    local_kwargs: Mapping[str, Any] | None = None,
) -> OrchestrationExecutor:
    """Resolve the active `OrchestrationExecutor` from `plugins.providers.orchestration`.

    - Selects the active `"orchestration"` port provider from `plugins_resolution` (or by loading
      `plugin_roots` + `plugin_layers` via `core/workflow/plugins.py`).
    - When `plugins.providers.orchestration` selects `"local"` or no external orchestration plugin
      is enabled/selected, returns `LocalOrchestrationExecutor(state_root=state_root, ...)`.
    - Raises `OrchestrationError` with clear code/message when a selected or ambiguous plugin
      provider is invalid, missing, disabled, failed to load, unselected, or fails initialization.
    """
    extra = dict(executor_kwargs) if executor_kwargs else {}
    selected_id = _selected_from_layers(plugin_layers)

    res = plugins_resolution
    if res is None:
        if plugin_roots is None and plugin_layers is None:
            return _instantiate_local(state_root, local_kwargs, extra)
        if plugin_roots is None and selected_id not in (None, "local"):
            raise OrchestrationError(
                f"orchestration backend {selected_id!r} requires plugins_resolution or plugin_roots",
                code="orchestration_plugin_unavailable",
                detail={"backend": selected_id},
            )
        res = plugins.load(list(plugin_roots or ()), list(plugin_layers or ()))

    problems = list(getattr(res, "problems", ()) or ())
    for prob in problems:
        if ": plugins.providers.orchestration:" in prob:
            raise OrchestrationError(
                prob,
                code="invalid_orchestration_config",
                detail={"problems": problems},
            )

    providers = (getattr(res, "providers", {}) or {}).get("orchestration") or []
    plugin_map = getattr(res, "plugins", {}) or {}
    if selected_id is not None and providers:
        matching = [item for item in providers if isinstance(item[0], str) and item[0].strip() == selected_id]
        providers = matching if matching else []

    if not providers:
        prob_id = _extract_selected_from_problems(problems)
        effective_selected = selected_id if selected_id is not None else prob_id
        if effective_selected is not None and not effective_selected.strip():
            raise OrchestrationError(
                "invalid blank orchestration provider id",
                code="invalid_orchestration_config",
                detail={"orchestration": effective_selected, "problems": problems},
            )
        if effective_selected is not None:
            effective_selected = effective_selected.strip()
        if effective_selected == "local" and "local" not in plugin_map:
            return _instantiate_local(state_root, local_kwargs, extra)
        if effective_selected not in (None, "local") or any(
            p.startswith("providers.orchestration:") for p in problems
        ):
            _raise_provider_problem(res, problems, effective_selected)
        for pid, plugin in plugin_map.items():
            provides = getattr(plugin, "provides", ()) or ()
            if (
                getattr(plugin, "enabled", False)
                and not getattr(plugin, "loaded", False)
                and any(isinstance(e, dict) and e.get("provider") == "orchestration" for e in provides)
            ):
                _raise_provider_problem(res, problems, pid)
        return _instantiate_local(state_root, local_kwargs, extra)

    pid, provider = providers[0]
    if not isinstance(pid, str) or not pid.strip():
        raise OrchestrationError(
            f"invalid orchestration provider id {pid!r}",
            code="invalid_orchestration_config",
            detail={"orchestration": pid},
        )
    pid = pid.strip()
    if provider is None:
        if pid == "local" and "local" not in plugin_map:
            return _instantiate_local(state_root, local_kwargs, extra)
        _raise_provider_problem(res, problems, pid)
    if pid == "local" and provider is LocalOrchestrationExecutor:
        return _instantiate_local(state_root, local_kwargs, extra)

    if isinstance(provider, OrchestrationExecutor) and not isinstance(provider, type):
        if extra:
            raise OrchestrationError(
                f"pre-instantiated provider from plugin {pid!r} does not accept executor_kwargs",
                code="invalid_orchestration_config",
                detail={"backend": pid, "keys": sorted(extra)},
            )
        return provider

    if callable(provider):
        try:
            instance = provider(**extra)
        except (TypeError, ValueError) as exc:
            raise OrchestrationError(
                f"invalid configuration for orchestration plugin {pid!r}: {exc}",
                code="invalid_orchestration_config",
                detail={"backend": pid},
            ) from exc
        except Exception as exc:  # noqa: BLE001 - normalize plugin constructor error
            raise OrchestrationError(
                f"orchestration backend plugin {pid!r} failed to initialize: {exc}",
                code="orchestration_plugin_init_failed",
                detail={"backend": pid},
            ) from exc
    else:
        if extra:
            raise OrchestrationError(
                f"non-callable provider from plugin {pid!r} does not accept executor_kwargs",
                code="invalid_orchestration_config",
                detail={"backend": pid, "keys": sorted(extra)},
            )
        instance = provider

    if not isinstance(instance, OrchestrationExecutor):
        raise OrchestrationError(
            f"provider from plugin {pid!r} does not implement OrchestrationExecutor",
            code="orchestration_invalid_provider",
            detail={"backend": pid},
        )
    return instance
