"""Headless runner discovery (standard library only; no host-specific logic)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def discover_runners(root: Path) -> dict[str, object]:
    """Import `<root>/*/runner/__init__.py` and map `host` -> runner instance.

    A runner is any class exported in the package's `__all__` that has a string `host`
    and a `build_argv` method. A package that fails to import is skipped, so one broken
    adapter does not hide the others.
    """
    runners: dict[str, object] = {}
    root = Path(root)
    if not root.is_dir():
        return runners
    for init in sorted(root.glob("*/runner/__init__.py")):
        name = f"_loome_runner_{init.parent.parent.name.replace('-', '_')}"
        spec = importlib.util.spec_from_file_location(
            name, init, submodule_search_locations=[str(init.parent)]
        )
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(name, None)
            continue
        for attr in getattr(module, "__all__", ()):
            obj = getattr(module, attr, None)
            if isinstance(obj, type) and isinstance(getattr(obj, "host", None), str) \
                    and hasattr(obj, "build_argv"):
                runners.setdefault(obj.host, obj())
    return runners
