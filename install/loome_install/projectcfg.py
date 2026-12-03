"""Where a project's config lives: the one resolver every config lookup goes through.

A project's config (`project.json`, `rules.md`, `loome.json`, `connectors.json`, ...) is read from

 1. the central place, `<central_dir>/.loome/projects/<slug>/config/`, when the checkout asked about
    shares its git common dir with the recorded central worktree (any branch or linked worktree of
    the project repo), or is mapped (`local/repos.json`) to a project root that does; so every
    checkout and business repo reads the one current config of the default branch;
 2. else the legacy `<repo>/.loome/config/` of the checkout, or of the project root the repo is
    mapped to: unchanged behaviour for installs without a central place; a checkout whose main
    moved the config but whose machine has no central place reads its own only
    `.loome/projects/<slug>/config/` the same way (central=False). The central config must lie
    inside the central worktree with no symlink on the way.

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
import sys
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


def safe_slug(slug) -> bool:
    return (isinstance(slug, str) and bool(slug) and slug not in (".", "..") and not slug.startswith(".")
            and not any(c in slug for c in "/\\\0"))


def _clean_dir(base: Path, *parts: str) -> Path | None:
    """base/parts as a directory that is inside base (resolved) with no symlink on the way down."""
    cur = base
    try:
        for part in parts:
            cur = cur / part
            if cur.is_symlink():
                return None
        if not cur.is_dir():
            return None
        cur.resolve().relative_to(base.resolve())
    except (OSError, ValueError):
        return None
    return cur


def central_slugs(central: Path) -> list[str]:
    base = central / CENTRAL_BASE
    try:
        names = sorted(d.name for d in base.iterdir() if safe_slug(d.name))
    except OSError:
        return []
    return [n for n in names if _clean_dir(central, ".loome", "projects", n, "config") is not None]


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
    if not (safe_slug(slug) and _clean_dir(central, ".loome", "projects", slug, "config") is not None):
        found = central_slugs(central)
        slug = central.name if central.name in found else (found[0] if len(found) == 1 else None)
    return (central, slug) if slug else None


def missing_central(install_root: Path | None = None) -> Path | None:
    """The recorded central worktree when its `.git` is gone (deleted, moved, never created here)."""
    raw = environment(Path(install_root) if install_root else default_root()).get("central_dir")
    if isinstance(raw, str) and raw and not (Path(raw) / ".git").exists():
        return Path(raw)
    return None


def central_config_dir(install_root: Path | None = None) -> Path | None:
    place = central_place(install_root)
    return place[0] / CENTRAL_BASE / place[1] / "config" if place else None


def _shares_central(path: Path, place: tuple[Path, str] | None) -> bool:
    if place is None:
        return False
    a, b = common_dir(path), common_dir(place[0])
    return a is not None and a == b


def _central_cfg(place: tuple[Path, str], root: Path) -> ProjectConfig | None:
    cfg = _clean_dir(place[0], ".loome", "projects", place[1], "config")
    return ProjectConfig(cfg, root, place[1], True) if cfg is not None else None


def _own_config(base: Path) -> ProjectConfig | None:
    """The config in the checkout's own working tree: `.loome/config/`; failing that, a project
    whose main moved its config (`.loome/projects/<slug>/config/`) read by a machine without a
    central place: the only such directory, whose slug matches `delivery.project` when it names one."""
    if (base / LEGACY_REL).is_dir():
        return ProjectConfig(base / LEGACY_REL, base)
    try:
        slugs = [d.name for d in (base / CENTRAL_BASE).iterdir()
                 if safe_slug(d.name) and _clean_dir(base, ".loome", "projects", d.name, "config")]
    except OSError:
        return None
    if len(slugs) != 1:
        return None
    cfg = base / CENTRAL_BASE / slugs[0] / "config"
    try:
        named = (json.loads((cfg / "project.json").read_text(encoding="utf-8")).get("delivery") or {}).get("project")
    except (OSError, ValueError, AttributeError):
        named = None
    if named and named != slugs[0]:
        return None
    return ProjectConfig(cfg, base, slugs[0], False)


def has_config(project: Path, install_root: Path | None = None) -> bool:
    """Whether `project` (a repo root) is a project repo: its own config (legacy, or a moved copy in
    its working tree), or a config in the central place of its repo."""
    project = Path(project)
    if _own_config(project) is not None:
        return True
    place = central_place(install_root)
    return _shares_central(project, place) and _central_cfg(place, project) is not None


_NOTED: set[str] = set()


def _belongs_to(found: ProjectConfig, slug: str) -> bool:
    if found.slug == slug:
        return True
    try:
        named = (json.loads((found.config_dir / "project.json").read_text(encoding="utf-8"))
                 .get("delivery") or {}).get("project")
    except (OSError, ValueError, AttributeError):
        named = None
    return named == slug or slug in remote_config_slugs(found.project_root)


def project_config(path: str | Path | None, install_root: Path | None = None,
                   mapped: bool = True) -> ProjectConfig | None:
    """The config of the project `path` belongs to, or None. See the module docstring for the order.
    With `mapped` off only the checkout's own config counts (what a project repo's clone has).
    When the recorded central worktree is missing, a result that belongs to the central project
    (its slug, `delivery.project`, or a slug its remote default branch holds) is withheld with a
    one-time note; other projects keep their own config."""
    if path is None:
        return None
    root = Path(install_root) if install_root else default_root()
    found = _resolve(path, root, mapped)
    gone = missing_central(root) if found is not None else None
    if gone is None:
        return found
    slug = environment(root).get("central_slug")
    if not safe_slug(slug):
        slug = gone.name
    if not _belongs_to(found, slug):
        return found
    if str(gone) not in _NOTED:
        _NOTED.add(str(gone))
        print(f"loome: the recorded central config worktree {gone} is missing, so no local project "
              "config is used for this project; recreate it with `loome sync --central-from "
              "<project repo>`", file=sys.stderr)
    return None


def _resolve(path: str | Path, root: Path, mapped: bool) -> ProjectConfig | None:
    top = toplevel(Path(path))
    if top is None:
        return None
    place = central_place(root)
    if _shares_central(top, place):
        found = _central_cfg(place, top)
        if found:
            return found
    own = _own_config(top)
    if own is not None:
        return own
    project = mapped_project(top, root) if mapped else None
    if project is None:
        return None
    if _shares_central(project, place):
        found = _central_cfg(place, project)
        if found:
            return found
    return _own_config(project)


def mapped_project(repo_root: Path, install_root: Path | None = None) -> Path | None:
    """The project root whose registry lists `repo_root` (the `local/repos.json` map), when the
    repo has no config of its own and the project has one."""
    root = Path(install_root) if install_root else default_root()
    try:
        data = json.loads((root / MAP_REL).read_text(encoding="utf-8"))
        projects = data.get("projects") if isinstance(data, dict) else None
        if not isinstance(projects, dict):
            return None
        if has_config(Path(repo_root), root):
            return None
        want = str(Path(repo_root).resolve())
        for project, members in sorted(projects.items()):
            if isinstance(members, list) and want in members and has_config(Path(project), root):
                return Path(project)
    except (OSError, ValueError, AttributeError):
        return None
    return None


def default_remote_ref(repo: Path) -> str | None:
    ref = _git(repo, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    if ref:
        return ref
    for guess in ("origin/main", "origin/master"):
        if _git(repo, "rev-parse", "-q", "--verify", f"refs/remotes/{guess}"):
            return guess
    return None


def remote_config_slugs(repo: Path, ref: str | None = None) -> list[str]:
    """The slugs whose `.loome/projects/<slug>/config/` the remote default branch (as last fetched)
    holds: what a fresh machine learns before any central place exists."""
    ref = ref or default_remote_ref(repo)
    if not ref:
        return []
    names = _git(repo, "ls-tree", "-d", "--name-only", f"{ref}:.loome/projects").splitlines()
    return sorted(n.strip() for n in names
                  if safe_slug(n.strip()) and _git(repo, "rev-parse", "-q", "--verify",
                                                   f"{ref}:.loome/projects/{n.strip()}/config"))


def central_location(repo: Path, install_root: Path | None = None) -> str | None:
    """Where the repo's project config lives centrally, when it does: this machine's central place,
    or (on a machine without one yet) the remote default branch as last fetched. None otherwise."""
    repo = Path(repo)
    found = project_config(repo, install_root, mapped=False)
    if found is not None and found.central:
        return str(found.config_dir)
    if (repo / ".git").exists():
        slugs = remote_config_slugs(repo)
        if slugs:
            return f".loome/projects/{slugs[0]}/config/ on the remote default branch"
    return None
