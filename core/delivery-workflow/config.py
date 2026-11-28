"""Find and read the project's delivery config (.loome/config/delivery.json).

Python standard library only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
CONFIG_REL = Path(".loome") / "config" / "delivery.json"


class ConfigError(Exception):
    pass


def git_toplevel(cwd: Path) -> Path | None:
    proc = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
                          capture_output=True, text=True)
    return Path(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip() else None


def state_root() -> Path | None:
    sys.path.insert(0, str(LOOME_ROOT / "install"))
    try:
        from loome_install.common import active_scope, resolve_state_root  # noqa: E402
    except ImportError:
        return None
    scope = active_scope(Path.cwd())
    if scope is None:
        return None
    root, _ = resolve_state_root(scope)
    return root


class Config:
    def __init__(self, path: Path | None, data: dict, root: Path):
        self.path, self.data, self.root = path, data, root

    @property
    def project(self) -> str | None:
        return self.data.get("project") or self.data.get("project_id")

    def resolve(self, value: str | None) -> Path | None:
        if not value:
            return None
        p = Path(value).expanduser()
        return p if p.is_absolute() else self.root / p

    @property
    def rules_path(self) -> Path | None:
        return self.resolve((self.data.get("intake") or {}).get("rules"))

    @property
    def workdir(self) -> Path | None:
        value = self.data.get("workdir")
        if value:
            return self.resolve(value)
        sr = state_root()
        return sr / "work" if sr else None

    def summary(self) -> dict:
        return {"config": str(self.path) if self.path else None, "root": str(self.root),
                "project": self.project, "intake_rules": str(self.rules_path) if self.rules_path else None,
                "intake_guide": str(self.resolve((self.data.get("intake") or {}).get("guide")) or "") or None,
                "workdir": str(self.workdir) if self.workdir else None,
                "entrypoints": self.data.get("entrypoints", {}),
                "project_docs": {k: str(self.resolve(v)) for k, v in (self.data.get("project_docs") or {}).items()}}


def load(explicit: str | None = None) -> Config:
    """--config, then LOOME_DELIVERY_CONFIG, then <git top level>/.loome/config/delivery.json.

    Without any config file the workflow still runs with an empty config rooted at the
    git top level (or the current directory), so intake works before a project is set up.
    """
    value = explicit or os.environ.get("LOOME_DELIVERY_CONFIG")
    top = git_toplevel(Path.cwd())
    if value:
        path = Path(value).expanduser().resolve()
        if not path.is_file():
            raise ConfigError(f"delivery config not found: {path}")
    else:
        path = (top / CONFIG_REL) if top else None
        if path is None or not path.is_file():
            return Config(None, {}, top or Path.cwd())
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ConfigError(f"{path}: not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ConfigError(f"{path}: schema_version must be 1")
    # A config at <repo>/.loome/config/delivery.json resolves against <repo>.
    root = path.parents[2] if path.parent.name == "config" and path.parent.parent.name == ".loome" else (top or path.parent)
    return Config(path, data, root)
