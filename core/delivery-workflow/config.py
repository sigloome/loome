"""Read the delivery settings from the project config (.loome/config/project.json).

Settings live in its `delivery` object; project docs and locations in `paths`
(router.md, "Project config"). Python standard library only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
CONFIG_REL = Path(".loome") / "config" / "project.json"
# paths.<name> keys this workflow reads; `requirements` defaults to <state-root>/requirements.
PATH_KEYS = ("intake_rules", "intake_guide", "requirements", "requirements_provider_rules")


class ConfigError(Exception):
    pass


def git_toplevel(cwd: Path) -> Path | None:
    proc = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
                          capture_output=True, text=True)
    return Path(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip() else None


def _safe_cwd() -> Path | None:
    try:
        return Path.cwd()
    except OSError:
        return None


def _is_existing_dir(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        return path.is_dir()
    except OSError:
        return False


def state_root() -> Path | None:
    env = os.environ.get("LOOME_STATE_ROOT")
    if env:
        return Path(env).expanduser()
    sys.path.insert(0, str(LOOME_ROOT / "install"))
    try:
        from loome_install.common import active_scope, resolve_state_root  # noqa: E402
    except ImportError:
        return None
    scope = active_scope(_safe_cwd())
    if scope is None:
        return None
    root, _ = resolve_state_root(scope)
    return root


def project_config(top: Path):
    """The project config of this checkout (loome_install.projectcfg): the central place, else the
    repo's own `.loome/config/`, else the project whose registry lists the repo. None without one."""
    sys.path.insert(0, str(LOOME_ROOT / "install"))
    try:
        from loome_install import projectcfg  # noqa: E402
        return projectcfg.project_config(top, LOOME_ROOT)
    except Exception as exc:  # noqa: BLE001 - no resolver: the checkout's own config, unless central
        try:
            recorded = bool(json.loads((LOOME_ROOT / "local" / "environment.json").read_text(
                encoding="utf-8")).get("central_dir"))
        except Exception:  # noqa: BLE001
            recorded = False
        if recorded:
            print(f"loome: cannot resolve the project config ({exc}); a central place is recorded, "
                  "so no local copy is used", file=sys.stderr)
            return None
        own = top / CONFIG_REL.parent
        return SimpleNamespace(config_dir=own, project_root=top, central=False) if own.is_dir() else None
    finally:
        sys.path.pop(0)


class Config:
    def __init__(self, path: Path | None, data: dict, root: Path, central: bool = False):
        self.path, self.root, self.central = path, root, central
        self.delivery = data.get("delivery") or {}
        self.paths = data.get("paths") or {}

    @property
    def project(self) -> str | None:
        return self.delivery.get("project")

    def path_of(self, name: str) -> Path | None:
        value = self.paths.get(name)
        if not value:
            return None
        p = Path(value).expanduser()
        return p if p.is_absolute() else self.root / p

    @property
    def rules_path(self) -> Path | None:
        return self.path_of("intake_rules")

    @property
    def workdir(self) -> Path | None:
        value = self.path_of("requirements")
        if value:
            return value
        sr = state_root()
        return sr / "requirements" if sr else None

    def summary(self) -> dict:
        paths = {name: str(self.path_of(name)) if self.path_of(name) else None for name in PATH_KEYS}
        paths["requirements"] = str(self.workdir) if self.workdir else None
        return {"config": str(self.path) if self.path else None, "root": str(self.root),
                "project": self.project, "paths": paths,
                "entrypoints": self.delivery.get("entrypoints", {})}


def load(explicit: str | None = None, cwd: Path | None = None) -> Config:
    """--config, then LOOME_PROJECT_CONFIG, then <git top level>/.loome/config/project.json,
    then, for a business repo a project's registry lists (`loome repos sync`), that project's.

    Without a config file the workflow still runs with empty settings rooted at the git
    top level (or the current directory), so intake works before a project is set up.
    """
    value = explicit or os.environ.get("LOOME_PROJECT_CONFIG")
    base_cwd = cwd if cwd is not None else _safe_cwd()
    top = git_toplevel(base_cwd) if _is_existing_dir(base_cwd) else None
    root: Path | None = None
    central = False
    if value:
        try:
            path = Path(value).expanduser().resolve()
        except OSError as exc:
            raise ConfigError(f"cannot resolve project config {value!r}: {exc}") from exc
        if not path.is_file():
            raise ConfigError(f"project config not found: {path}")
    else:
        path = None
        found = project_config(top) if top else None
        if found is not None:
            path, root = found.config_dir / "project.json", found.project_root
            central = bool(found.central)
        if path is None or not path.is_file():
            return Config(None, {}, top or (base_cwd if base_cwd is not None else Path.home()))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ConfigError(f"{path}: not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: must be a JSON object")
    for key in ("delivery", "paths"):
        if key in data and not isinstance(data[key], dict):
            raise ConfigError(f"{path}: `{key}` must be an object")
    # A config at <repo>/.loome/config/project.json resolves against <repo>; one from the central
    # place against the checkout (project_root), never the central worktree.
    if root is None:
        in_repo = path.parent.name == "config" and path.parent.parent.name == ".loome"
        root = path.parents[2] if in_repo else (top or path.parent)
    return Config(path, data, root, central)
