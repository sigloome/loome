"""Test helper: load one plugin with a stub context and a fake HOME, and call one point."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.workflow import plugins  # noqa: E402


def stub_context(**fields):
    base = {"run_id": "run-test", "channel": "test", "conversation_id": "c", "actor_id": "a", "extra": {}}
    return types.SimpleNamespace(**{**base, **fields})


def call_point(plugin_dir: Path, point: str, config: dict | None = None, ctx=None, **kwargs):
    """(Resolution, HookResult) of `point` with only the plugin in `plugin_dir` enabled."""
    plugin_dir = Path(plugin_dir).resolve()
    manifest = json.loads((plugin_dir / plugins.MANIFEST).read_text(encoding="utf-8"))
    pid = manifest["extensions"]["loome"]["id"]
    section = {"enabled": [pid], "config": {pid: config} if config else {}}
    with tempfile.TemporaryDirectory(prefix="loome-plugin-home-") as home, \
            mock.patch.dict(os.environ, {"HOME": home, "CODEX_HOME": str(Path(home) / ".codex")}):
        res = plugins.load([("test", plugin_dir.parent)],
                           [plugins.Layer(plugins.PROJECT, "test", section)])
        if not res.plugins[pid].loaded:
            raise AssertionError(f"{pid} did not load: {res.plugins[pid].reasons}")
        return res, res.registry.call(point, ctx=ctx or stub_context(), **kwargs)
