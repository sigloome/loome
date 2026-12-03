"""Where a project's config lives: the one resolver every config lookup goes through.

A project's config (`project.json`, `rules.md`, `loome.json`, `connectors.json`, ...) is read from

 1. the central place, `<central_dir>/.loome/projects/<slug>/config/`, when the checkout asked about
    shares its git common dir with the recorded central worktree (any branch or linked worktree of
    the project repo), or is mapped (`local/repos.json`) to a project root that does; so every
    checkout and business repo reads the one current config of the default branch;
 2. else the legacy `<repo>/.loome/config/` of the checkout, or of the project root the repo is
    mapped to: unchanged behaviour for installs without a central place.

`project_root` is always the checkout itself (the git toplevel, or the mapped project root for a
business repo), never the central worktree: `paths.*` and the repository registry resolve against it.
The central worktree is a tool of this resolver only; swapping this one function for online storage
leaves the call sites alone.

Standard library only: core hooks and the delivery workflow import this module next to
`loome_install.repos` (they already put `<install>/install` on `sys.path` for it), and it never
raises on bad state.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

LOOME_DIRNAME = ".loome"
LEGACY_REL = Path(".loome") / "config"
CENTRAL_BASE = Path(".loome") / "projects"
ENVIRONMENT_REL = Path("local") / "environment.json"
MAP_REL = Path("local") / "repos.json"


def default_root() -> Path:
    """The install root this module is installed in; from a source checkout (it has dev/, which is
    never installed) the user install, so a checkout run reads the same state as the installed hooks."""
    here = Path(__file__).resolve().parents[2]
    return Path.home() / LOOME_DIRNAME if (here / "dev").is_dir() else here


@dataclass(frozen=True)
class ProjectConfig:
    config_dir: Path            # the directory holding project.json, rules.md, ...
    project_root: Path          # the checkout `paths.*` resolve against
    slug: str | None = None     # the central project slug; None for a legacy config
    central: bool = False       # True when config_dir is in the central worktree


def _git(path: Path, *args: str) -> str:
    try:
        p = subprocess.run(["git", "-C", str(path), "-c", "core.fsmonitor=false",
                            "-c", "core.hooksPath=/dev/null", *args],
                           capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def toplevel(path: Path) -> Path | None:
    out = _git(path, "rev-parse", "--show-toplevel") if Path(path).is_dir() else ""
    return Path(out).resolve() if out else None


def common_dir(path: Path) -> Path | None:
    out = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir") if Path(path).is_dir() else ""
    return Path(out).resolve() if out else None


def environment(install_root: Path) -> dict:
    try:
        data = json.loads((Path(install_root) / ENVIRONMENT_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def central_slugs(central: Path) -> list[str]:
    base = central / CENTRAL_BASE
    try:
        return sorted(d.name for d in base.iterdir() if (d / "config").is_dir() and not d.is_symlink())
    except OSError:
        return []


def central_place(install_root: Path | None = None) -> tuple[Path, str] | None:
    """(central worktree, project slug) when a central place holds a project config here."""
    root = Path(install_root) if install_root else default_root()
    env = environment(root)
    raw = env.get("central_dir")
    if not isinstance(raw, str) or not raw:
        return None
    central = Path(raw)
    if not (central / ".git").exists():
        return None
    slug = env.get("central_slug")
    if not (isinstance(slug, str) and slug and (central / CENTRAL_BASE / slug / "config").is_dir()):
        found = central_slugs(central)
        slug = central.name if central.name in found else (found[0] if len(found) == 1 else None)
    return (central, slug) if slug else None


def central_config_dir(install_root: Path | None = None) -> Path | None:
    place = central_place(install_root)
    return place[0] / CENTRAL_BASE / place[1] / "config" if place else None


def _shares_central(path: Path, place: tuple[Path, str] | None) -> bool:
    if place is None:
        return False
    a, b = common_dir(path), common_dir(place[0])
    return a is not None and a == b


def has_config(project: Path, install_root: Path | None = None) -> bool:
    """Whether `project` (a repo root) is a project repo: a committed legacy config, or a config in
    the central place of its repo."""
    return (Path(project) / LEGACY_REL).is_dir() or _shares_central(Path(project), central_place(install_root))


def _central_cfg(place: tuple[Path, str], root: Path) -> ProjectConfig | None:
    cfg = place[0] / CENTRAL_BASE / place[1] / "config"
    return ProjectConfig(cfg, root, place[1], True) if cfg.is_dir() and not cfg.is_symlink() else None


def project_config(path: str | Path | None, install_root: Path | None = None,
                   mapped: bool = True) -> ProjectConfig | None:
    """The config of the project `path` belongs to, or None. See the module docstring for the order.
    With `mapped` off only the checkout's own config counts (what a project repo's clone has)."""
    if path is None:
        return None
    root = Path(install_root) if install_root else default_root()
    top = toplevel(Path(path))
    if top is None:
        return None
    place = central_place(root)
    if _shares_central(top, place):
        found = _central_cfg(place, top)
        if found:
            return found
    if (top / LEGACY_REL).is_dir():
        return ProjectConfig(top / LEGACY_REL, top)
    project = mapped_project(top, root) if mapped else None
    if project is None:
        return None
    if _shares_central(project, place):
        found = _central_cfg(place, project)
        if found:
            return found
    return ProjectConfig(project / LEGACY_REL, project) if (project / LEGACY_REL).is_dir() else None


def mapped_project(repo_root: Path, install_root: Path | None = None) -> Path | None:
    """The project root whose registry lists `repo_root` (the `local/repos.json` map), when the
    repo has no config of its own and the project has one (legacy or central)."""
    root = Path(install_root) if install_root else default_root()
    try:
        data = json.loads((root / MAP_REL).read_text(encoding="utf-8"))
        projects = data.get("projects") if isinstance(data, dict) else None
        if not isinstance(projects, dict):
            return None
        place = central_place(root)
        if (Path(repo_root) / LEGACY_REL).is_dir() or _shares_central(Path(repo_root), place) and \
                _central_cfg(place, Path(repo_root)):
            return None
        want = str(Path(repo_root).resolve())
        for project, members in sorted(projects.items()):
            if isinstance(members, list) and want in members and (
                    (Path(project) / LEGACY_REL).is_dir()
                    or (_shares_central(Path(project), place) and _central_cfg(place, Path(project)))):
                return Path(project)
    except (OSError, ValueError, AttributeError):
        return None
    return None
