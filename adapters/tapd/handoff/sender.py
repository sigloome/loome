"""TAPD handoff sender shim delegating confirmed sends to `adapters/tapd/callback/handler.py`."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent


def _load_handler():
    handler_path = HERE.parent / "callback" / "handler.py"
    spec = importlib.util.spec_from_file_location("loome_tapd_callback_handler", handler_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {handler_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def send(
    draft: dict[str, Any],
    *,
    dry_run: bool = False,
    client: Any = None,
    apply_updates: bool | None = None,
    workspace_id: str | int | None = None,
    author: str | None = None,
    state_root: str | Path | None = None,
    relay_id: str | None = None,
) -> dict[str, Any]:
    """Deliver (or dry-run) a confirmed TAPD issue callback draft."""
    return _load_handler().deliver(
        draft,
        client=client,
        dry_run=dry_run,
        apply_updates=apply_updates,
        workspace_id=workspace_id,
        author=author,
        state_root=state_root,
        relay_id=relay_id,
    )
