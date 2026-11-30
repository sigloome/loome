"""Connector proxy port: project connector loading, secret resolution and read-only tool filtering."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class ConnectorProxySpec:
    """Resolved server launch spec ready for an outside-sandbox proxy."""

    name: str
    command: str
    args: tuple[str, ...]
    env: dict[str, str] = field(default_factory=dict)
    allowed_tools: frozenset[str] = frozenset()


def load_project_connectors(project_root: Path) -> dict[str, dict[str, Any]]:
    """Load neutral server declarations from `<project>/.loome/config/connectors.json`."""
    root = Path(project_root).resolve()
    path = root / ".loome" / "config" / "connectors.json"
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        return {}
    try:
        path.resolve().relative_to(root)
    except ValueError:
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    servers = data.get("servers") if isinstance(data, dict) else None
    return dict(servers) if isinstance(servers, dict) else {}


def resolve_env(
    server: dict[str, Any],
    resolver: Callable[[str], str | None],
) -> tuple[dict[str, str], list[str]]:
    """Resolve a neutral server's `env` entries (`{"value": ...}` or `{"secret": NAME}`).

    Returns `(resolved_env, missing_secret_names)`. Missing or empty secrets are reported
    only by name; values are never logged.
    """
    resolved: dict[str, str] = {}
    missing: list[str] = []
    for var, spec in (server.get("env") or {}).items():
        if not isinstance(spec, dict):
            continue
        if "value" in spec:
            resolved[var] = str(spec["value"])
        elif "secret" in spec:
            name = str(spec["secret"])
            val = resolver(name)
            if val is None or val == "":
                missing.append(name)
            else:
                resolved[var] = val
    return resolved, missing


def filter_tools(
    server_name: str,
    tools: list[dict[str, Any]],
    allowlist: frozenset[str],
) -> list[dict[str, Any]]:
    """Keep only tool descriptors whose `name` is in `allowlist`."""
    return [t for t in tools if isinstance(t, dict) and t.get("name") in allowlist]
