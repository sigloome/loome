"""Read the delivery settings from the project config (.loome/config/project.json).

Settings live in its `delivery` object; project docs and locations in `paths`
(router.md, "Project config"). Python standard library only.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
CONFIG_REL = Path(".loome") / "config" / "project.json"
# paths.<name> keys this workflow reads; `requirements` defaults to <state-root>/requirements.
PATH_KEYS = ("intake_rules", "intake_guide", "requirements", "requirements_provider_rules")

AUTO_ACCEPT_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "max_retries": 3,
    "rebase_retries": 2,
    "fetch_retries": 3,
    "retry_backoff_seconds": 60,
    "max_backoff_seconds": 1800,
    "continue_on": ["check_failed", "review_must_fix", "rebase_conflict", "check_timeout"],
    "rebase_on": ["main_moved"],
    "backoff_on": ["fetch_failed", "review_quota", "review_malformed", "review_empty",
                   "review_unavailable", "review_timeout", "review_failed"],
}
_AUTO_ACCEPT_KEYS = frozenset(AUTO_ACCEPT_DEFAULTS.keys())
_AUTO_ACCEPT_INT_KEYS = (
    "max_retries",
    "rebase_retries",
    "fetch_retries",
    "retry_backoff_seconds",
    "max_backoff_seconds",
)
_AUTO_ACCEPT_LIST_KEYS = ("continue_on", "rebase_on", "backoff_on")


class ConfigError(Exception):
    pass


_SELF_APPLY_KEYS = frozenset({"check_timeout_s"})


def validate_self_apply(value: Any, where: str = "self_apply") -> dict[str, Any]:
    """Validate optional `self_apply` project config section."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: must be an object")
    for key in value:
        if key not in _SELF_APPLY_KEYS:
            allowed = ", ".join(sorted(_SELF_APPLY_KEYS))
            raise ConfigError(f"{where}: unknown key {key!r} (allowed: {allowed})")
    out: dict[str, Any] = {}
    if "check_timeout_s" in value and value["check_timeout_s"] is not None:
        timeout = value["check_timeout_s"]
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            raise ConfigError(f"{where}.check_timeout_s: must be a positive integer")
        out["check_timeout_s"] = timeout
    return out


def validate_auto_accept(value: Any, where: str = "auto_accept") -> dict[str, Any]:
    """Validate and normalize a per-repo `auto_accept` policy (bool or object).

    Defaults to disabled (`enabled: False`). Raises ConfigError on invalid types,
    unknown keys, negative counts, or backoff bounds violations.
    """
    if value is None:
        return copy.deepcopy(AUTO_ACCEPT_DEFAULTS)
    if isinstance(value, bool):
        out = copy.deepcopy(AUTO_ACCEPT_DEFAULTS)
        out["enabled"] = value
        return out
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: must be a boolean or an object")
    for key in value:
        if key not in _AUTO_ACCEPT_KEYS:
            allowed = ", ".join(sorted(_AUTO_ACCEPT_KEYS))
            raise ConfigError(f"{where}: unknown key {key!r} (allowed: {allowed})")
    if "enabled" in value and not isinstance(value["enabled"], bool):
        raise ConfigError(f"{where}.enabled: must be a boolean")
    for key in _AUTO_ACCEPT_INT_KEYS:
        if key in value:
            item = value[key]
            if isinstance(item, bool) or not isinstance(item, int) or item < 0:
                raise ConfigError(f"{where}.{key}: must be a non-negative integer")
    for key in _AUTO_ACCEPT_LIST_KEYS:
        if key in value:
            item = value[key]
            if not isinstance(item, list) or not all(isinstance(x, str) and x.strip() for x in item):
                raise ConfigError(f"{where}.{key}: must be a list of non-empty strings")
    out = copy.deepcopy(AUTO_ACCEPT_DEFAULTS)
    for key, item in value.items():
        out[key] = [x.strip() for x in item] if key in _AUTO_ACCEPT_LIST_KEYS else item
    if out["retry_backoff_seconds"] > out["max_backoff_seconds"]:
        raise ConfigError(f"{where}: retry_backoff_seconds must be <= max_backoff_seconds")
    return out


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
        self.self_apply = data.get("self_apply") or {}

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

    def _find_repo_auto_accept(self, repo: str | Path | None = None, name: str | None = None) -> tuple[bool, dict[str, Any]]:
        repos_cfg = self.delivery.get("repositories")
        if not isinstance(repos_cfg, dict):
            return False, copy.deepcopy(AUTO_ACCEPT_DEFAULTS)
        candidates: list[str] = []
        if isinstance(name, str) and name.strip():
            candidates.append(name.strip())
        if repo is not None:
            repo_str = str(repo)
            if repo_str in repos_cfg:
                candidates.append(repo_str)
            repo_path = Path(repo)
            if repo_path.name and repo_path.name not in candidates:
                candidates.append(repo_path.name)
            try:
                if self.project and repo_path.resolve() == self.root.resolve() and self.project not in candidates:
                    candidates.append(self.project)
            except OSError:
                pass
        for key in candidates:
            entry = repos_cfg.get(key)
            if isinstance(entry, dict) and "auto_accept" in entry:
                where = f"{self.path or 'config'}: delivery.repositories.{key}.auto_accept"
                return True, validate_auto_accept(entry["auto_accept"], where)
        return False, copy.deepcopy(AUTO_ACCEPT_DEFAULTS)

    def repo_auto_accept(self, repo: str | Path | None = None, name: str | None = None) -> dict[str, Any]:
        """Return the normalized `auto_accept` policy for a repository (default: disabled)."""
        _found, policy = self._find_repo_auto_accept(repo=repo, name=name)
        return policy

    def summary(self) -> dict:
        paths = {name: str(self.path_of(name)) if self.path_of(name) else None for name in PATH_KEYS}
        paths["requirements"] = str(self.workdir) if self.workdir else None
        return {"config": str(self.path) if self.path else None, "root": str(self.root),
                "project": self.project, "paths": paths,
                "entrypoints": self.delivery.get("entrypoints", {})}


def load(explicit: str | None = None, cwd: Path | None = None, *, ignore_env: bool = False) -> Config:
    """--config, then LOOME_PROJECT_CONFIG (unless `ignore_env=True`), then <git top level>/.loome/config/project.json,
    then, for a business repo a project's registry lists (`loome repos sync`), that project's.

    Without a config file the workflow still runs with empty settings rooted at the git
    top level (or the current directory), so intake works before a project is set up.
    """
    value = explicit or (None if ignore_env else os.environ.get("LOOME_PROJECT_CONFIG"))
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
    for key in ("delivery", "paths", "self_apply"):
        if key in data and not isinstance(data[key], dict):
            raise ConfigError(f"{path}: `{key}` must be an object")
    if "self_apply" in data:
        validate_self_apply(data["self_apply"], f"{path}: self_apply")
    delivery_obj = data.get("delivery") or {}
    if "self_apply" in delivery_obj:
        validate_self_apply(delivery_obj["self_apply"], f"{path}: delivery.self_apply")
    if "repositories" in delivery_obj:
        repos_cfg = delivery_obj["repositories"]
        if not isinstance(repos_cfg, dict):
            raise ConfigError(f"{path}: `delivery.repositories` must be an object")
        for repo_name, repo_cfg in repos_cfg.items():
            if not isinstance(repo_cfg, dict):
                raise ConfigError(f"{path}: `delivery.repositories.{repo_name}` must be an object")
            if "auto_accept" in repo_cfg:
                validate_auto_accept(
                    repo_cfg["auto_accept"],
                    f"{path}: delivery.repositories.{repo_name}.auto_accept",
                )
    # A config at <repo>/.loome/config/project.json resolves against <repo>; one from the central
    # place against the checkout (project_root), never the central worktree.
    if root is None:
        in_repo = path.parent.name == "config" and path.parent.parent.name == ".loome"
        root = path.parents[2] if in_repo else (top or path.parent)
    return Config(path, data, root, central)


def resolve_repo_auto_accept_explicit(
    repo: str | Path,
    *,
    conf: Config | None = None,
    name: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Resolve `(configured, policy)` for `repo`'s `delivery.repositories.<repo>.auto_accept`.

    `configured` is True when an explicit `auto_accept` entry was found for `repo` (or `name`),
    False when falling back to `AUTO_ACCEPT_DEFAULTS`.

    Lookup order:
    1. Explicit `conf` (if provided).
    2. Project config discovered from `repo` (central place, `.loome/config/project.json`, or mapped project).
    3. Repository-local `dev/loome-project.json` when present (for repos that keep their delivery config there).
    4. `(False, AUTO_ACCEPT_DEFAULTS)` (`enabled: False`).
    """
    repo_path = Path(repo)
    if conf is not None:
        found, policy = conf._find_repo_auto_accept(repo=repo_path, name=name)
        if found:
            return True, policy
    if repo_path.is_dir():
        try:
            loaded = load(cwd=repo_path, ignore_env=True)
        except ConfigError:
            # Fail closed when a discovered project config for `repo` is malformed,
            # rather than silently falling through to `dev/loome-project.json`.
            return True, copy.deepcopy(AUTO_ACCEPT_DEFAULTS)
        found, policy = loaded._find_repo_auto_accept(repo=repo_path, name=name)
        if found:
            return True, policy
        dev_cfg = repo_path / "dev" / "loome-project.json"
        if not dev_cfg.parent.is_symlink() and not dev_cfg.is_symlink() and dev_cfg.is_file():
            try:
                loaded_dev = load(explicit=str(dev_cfg), cwd=repo_path, ignore_env=True)
            except ConfigError:
                return True, copy.deepcopy(AUTO_ACCEPT_DEFAULTS)
            found, policy = loaded_dev._find_repo_auto_accept(repo=repo_path, name=name)
            if found:
                return True, policy
    return False, copy.deepcopy(AUTO_ACCEPT_DEFAULTS)


def resolve_repo_auto_accept(
    repo: str | Path,
    *,
    conf: Config | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    """Resolve the normalized `auto_accept` policy for `repo` (default: disabled)."""
    _configured, policy = resolve_repo_auto_accept_explicit(repo, conf=conf, name=name)
    return policy


def resolve_self_apply_check_timeout(repo: str | Path, *, conf: Config | None = None) -> int | None:
    """Resolve optional `self_apply.check_timeout_s` from project config or `dev/loome-project.json`."""
    def _extract(cfg_obj: Config) -> int | None:
        for section, where in (
            (cfg_obj.delivery.get("self_apply"), f"{cfg_obj.path or 'config'}: delivery.self_apply"),
            (cfg_obj.self_apply, f"{cfg_obj.path or 'config'}: self_apply"),
        ):
            if section:
                parsed = validate_self_apply(section, where)
                if "check_timeout_s" in parsed:
                    return parsed["check_timeout_s"]
        return None

    if conf is not None:
        val = _extract(conf)
        if val is not None:
            return val
    repo_path = Path(repo)
    if repo_path.is_dir():
        try:
            loaded = load(cwd=repo_path, ignore_env=True)
            val = _extract(loaded)
            if val is not None:
                return val
        except ConfigError:
            return None
        dev_cfg = repo_path / "dev" / "loome-project.json"
        if not dev_cfg.parent.is_symlink() and not dev_cfg.is_symlink() and dev_cfg.is_file():
            try:
                loaded_dev = load(explicit=str(dev_cfg), cwd=repo_path, ignore_env=True)
                val = _extract(loaded_dev)
                if val is not None:
                    return val
            except ConfigError:
                return None
    return None
