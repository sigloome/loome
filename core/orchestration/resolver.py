"""Host-neutral resolver for the configured orchestration backend (`D-1f62f793`).

Follows `docs/design/plugin-contract.md` §3-§4: selects the active `"orchestration"`
exclusive port provider via `plugins.providers.orchestration` (from `core/workflow/plugins.py`),
falling back to `LocalOrchestrationExecutor` when no external provider is configured.
Contains no hardcoded host or tool names.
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
            selected = val if isinstance(val, str) else None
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


def resolve_backend_id(
    plugins_resolution: Any | None = None,
    *,
    plugin_roots: Sequence[tuple[str, Path]] | None = None,
    plugin_layers: Sequence[plugins.Layer] | None = None,
) -> str:
    """Return the active orchestration backend id from plugin config (defaults to `'local'`)."""
    res = plugins_resolution
    if res is None and (plugin_roots is not None or plugin_layers is not None):
        res = plugins.resolve(list(plugin_roots or ()), list(plugin_layers or ()))
    if res is None:
        return "local"

    providers = (getattr(res, "providers", {}) or {}).get("orchestration") or []
    if providers:
        return str(providers[0][0])

    explicit = _selected_from_layers(plugin_layers)
    if explicit is not None:
        return explicit.strip() or "local"

    candidates = _enabled_orchestration_plugins(res)
    if len(candidates) == 1:
        return candidates[0]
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
    if orch_problems:
        raise OrchestrationError(
            orch_problems[0],
            code="orchestration_provider_not_selected",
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
      provider is missing, disabled, failed to load, unselected, or fails initialization.
    """
    extra = dict(executor_kwargs) if executor_kwargs else {}
    selected_id = _selected_from_layers(plugin_layers)
    if selected_id is not None and not selected_id.strip():
        raise OrchestrationError(
            f"invalid orchestration provider {selected_id!r}: must be a non-empty string",
            code="invalid_orchestration_config",
            detail={"orchestration": selected_id},
        )
    if selected_id is not None:
        selected_id = selected_id.strip()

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
    providers = (getattr(res, "providers", {}) or {}).get("orchestration") or []

    # Check explicit `providers.orchestration` problems or broken selected plugin.
    if any(p.startswith("providers.orchestration:") for p in problems) or (
        selected_id not in (None, "local") and not providers
    ):
        # Extract selected id from problem string when `plugin_layers` wasn't passed directly.
        if selected_id is None:
            for prob in problems:
                if prob.startswith("providers.orchestration: '"):
                    rest = prob[len("providers.orchestration: '"):]
                    selected_id = rest.split("'", 1)[0]
                    break
        _raise_provider_problem(res, problems, selected_id)

    if not providers:
        # If an enabled plugin declaring the orchestration port failed to load (single plugin case),
        # surface its load error instead of silently falling back to local.
        plugin_map = getattr(res, "plugins", {}) or {}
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
