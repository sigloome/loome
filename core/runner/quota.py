"""Quota reading contract (standard library only; no host-specific logic)."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class QuotaBucket:
    """Remaining quota of one window of one pool."""

    pool: str
    window: str  # "5h" | "weekly"
    remaining_fraction: float  # 0.0 .. 1.0
    reset_at: str | None  # ISO-8601 UTC
    source: str
    read_at: str  # ISO-8601 UTC


class QuotaReader(Protocol):
    """Protocol implemented by adapters under adapters/<host>/quota/.

    `host` is the adapter's host name; `read` receives the configured pools of that host
    (`pools`: pool id -> its `delivery.scheduling.pools` entry) so renamed or added pools are
    read under their own ids. `read` raises on failure; the caller records the error.
    """

    host: str
    pools: tuple[str, ...]

    def read(self, env: Mapping[str, str] | None = None,
             pools: Mapping[str, Mapping] | None = None) -> list[QuotaBucket]: ...


def _load(root: Path):
    """Yield (adapter dir name, module or None, error or None) for `<root>/*/quota/__init__.py`.

    A package that fails to import is reported and skipped, so one broken adapter does not
    hide the others (as in core/runner/registry.py).
    """
    root = Path(root)
    if not root.is_dir():
        return
    for init in sorted(root.glob("*/quota/__init__.py")):
        adapter = init.parent.parent.name
        name = f"_loome_quota_{adapter.replace('-', '_')}"
        spec = importlib.util.spec_from_file_location(
            name, init, submodule_search_locations=[str(init.parent)]
        )
        if spec is None or spec.loader is None:
            yield adapter, None, "cannot load quota package"
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:  # noqa: BLE001 - reported per adapter
            sys.modules.pop(name, None)
            yield adapter, None, f"{type(exc).__name__}: {exc}"
            continue
        yield adapter, module, None


def discover_readers_with_errors(root: Path) -> tuple[list[QuotaReader], dict[str, str]]:
    """Collect `READER` objects from `<root>/*/quota/__init__.py`; also return {adapter: error}.

    Missing directories are skipped silently; modules without `READER` are ignored.
    """
    readers: list[QuotaReader] = []
    errors: dict[str, str] = {}
    for adapter, module, err in _load(root):
        if module is None:
            errors[adapter] = err or "import failed"
            continue
        reader = getattr(module, "READER", None)
        if reader is not None:
            readers.append(reader)
    return readers, errors


def discover_readers(root: Path) -> list[QuotaReader]:
    """Like `discover_readers_with_errors`, without the errors (broken adapters are skipped)."""
    return discover_readers_with_errors(root)[0]


def discover_default_pools_with_errors(root: Path) -> tuple[dict[str, dict], dict[str, str]]:
    """Merge each adapter quota package's `DEFAULT_POOLS` (pool id -> pool entry); also return {adapter: error}.

    An entry may carry `task_rank` (task type -> position, lower first), which the scheduling
    loader turns into the tool-neutral `task_types` default.
    """
    out: dict[str, dict] = {}
    errors: dict[str, str] = {}
    for adapter, module, err in _load(root):
        if module is None:
            errors[adapter] = err or "import failed"
            continue
        defaults = getattr(module, "DEFAULT_POOLS", None)
        if isinstance(defaults, dict):
            for pool, entry in defaults.items():
                if isinstance(pool, str) and isinstance(entry, dict):
                    out.setdefault(pool, dict(entry))
    return out, errors


def discover_default_pools(root: Path) -> dict[str, dict]:
    """Like `discover_default_pools_with_errors`, without the errors (broken adapters are skipped)."""
    return discover_default_pools_with_errors(root)[0]
