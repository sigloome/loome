"""loome repos: which project a business repo belongs to, so sessions there get the project's rules.

A project repo (one with a committed `.loome/config/`) names its business repos in its repository
registry (`paths.repositories` in `.loome/config/project.json`, default `project/repositories.md`):
table rows with a clone URL link and a sibling path in backticks (`../name`). `loome repos sync`
turns that into a machine-level map in the user install, `<install>/local/repos.json`:

    {"generated_by": "loome repos sync", "projects": {"<project root>": ["<repo root>", ...]}}

The session-start hook (core/hooks/session_rules.py) and the delivery config lookup
(core/delivery-workflow/config.py) read it: a repo without its own `.loome/config/` that the map
lists gets that project's rules and project config. Nothing is written into the business repos.
Standard library only; the hook imports this module, so it never raises on bad state.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

GENERATED = "loome repos sync"
MAP_REL = Path("local") / "repos.json"
REGISTRY = "project/repositories.md"
CONFIG_DIR = Path(".loome") / "config"

_ROW_URL = re.compile(r"\]\(((?:https?|ssh|git|file)://[^)\s]+|git@[^)\s]+|/[^)\s]+)\)")
_ROW_PATH = re.compile(r"`(\.\./(?!\.\.?/?`)[^`/]+)/?`")


def _toplevel(path: Path) -> Path | None:
    try:
        p = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(p.stdout.strip()).resolve() if p.returncode == 0 and p.stdout.strip() else None


def is_repo_root(path: Path) -> bool:
    return path.is_dir() and _toplevel(path) == path.resolve()


def registry_path(project: Path) -> Path:
    rel = REGISTRY
    try:
        cfg = json.loads((project / CONFIG_DIR / "project.json").read_text(encoding="utf-8"))
        rel = ((cfg.get("paths") or {}).get("repositories")) or REGISTRY
    except (OSError, ValueError, AttributeError):
        pass
    return project / rel


OPT_OUT = "loome-rules: off"


def registry(project: Path) -> list[tuple[str, str]]:
    """(clone URL, sibling path) per registry row that names both."""
    return [(u, p) for u, p, _off in registry_rows(project)]


def is_loome_checkout(path: Path) -> bool:
    """loome's own source checkout: it has its own AGENTS.md, so the team rules stay out."""
    return (path / "install" / "loome.py").is_file() and (path / "core" / "router.md").is_file()


def registry_rows(project: Path) -> list[tuple[str, str, bool]]:
    """(clone URL, sibling path, opted out) per registry row that names both. A row whose text
    holds `loome-rules: off` (in any cell) keeps its repo out of `repos sync`."""
    try:
        text = registry_path(project).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        if not line.lstrip().startswith("|"):
            continue
        u, p = _ROW_URL.search(line), _ROW_PATH.search(line)
        if u and u.group(1).startswith("/") and not Path(u.group(1)).is_dir():
            u = None  # a link to a document by absolute path, not a local clone source
        if u and p and all((u.group(1), p.group(1)) != (a, b) for a, b, _ in out):
            out.append((u.group(1), p.group(1), OPT_OUT in line))
    return out


def load(install_root: Path) -> dict:
    try:
        data = json.loads((install_root / MAP_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        return {}
    return {str(k): [str(r) for r in v if isinstance(r, str)]
            for k, v in projects.items() if isinstance(v, list)}


def project_for(install_root: Path, repo_root: Path) -> Path | None:
    """The project whose registry lists repo_root, when repo_root has no project config of its own."""
    try:
        if (repo_root / CONFIG_DIR).is_dir():
            return None
        want = str(repo_root.resolve())
        for project, members in sorted(load(install_root).items()):
            if want in members and (Path(project) / CONFIG_DIR).is_dir():
                return Path(project)
    except OSError:
        return None
    return None


def wanted(project: Path) -> tuple[list[str], list[str]]:
    """(registered repo roots present on disk, registered paths not cloned) for a project."""
    present, missing = [], []
    for _url, rel, off in registry_rows(project):
        dest = (project / rel).resolve()
        if dest == project.resolve() or off or is_loome_checkout(dest):
            continue
        (present if is_repo_root(dest) else missing).append(str(dest))
    return present, missing


def write(install_root: Path, projects: dict) -> None:
    path = install_root / MAP_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"generated_by": GENERATED, "projects": {k: sorted(set(v)) for k, v in sorted(projects.items()) if v}}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def sync(install_root: Path, project: Path | None, remove: bool, out) -> int:
    """Rewrite the map entries of one project (or of every mapped project). 0 ok, 1 conflicts, 2 bad input."""
    current = load(install_root)
    if project is not None:
        top = _toplevel(project)
        if top is None or not (top / CONFIG_DIR).is_dir():
            print(f"loome repos: {project} is not a project repo (no .loome/config/ at its root)", file=out)
            return 2
        targets = [top]
    else:
        targets = [Path(p) for p in current]
    status = 0
    for proj in targets:
        key = str(proj)
        current.pop(key, None)
        if remove:
            print(f"removed {key}", file=out)
            continue
        if not (proj / CONFIG_DIR).is_dir():
            print(f"dropped {key}: no longer a project repo", file=out)
            continue
        present, missing = wanted(proj)
        taken = {r: p for p, rs in current.items() for r in rs}
        mine = []
        for r in present:
            if r in taken:
                print(f"CONFLICT {r}: already belongs to {taken[r]}; left there", file=out)
                status = 1
            elif (Path(r) / CONFIG_DIR).is_dir():
                print(f"NOTE    {r}: has its own .loome/config/; its own rules apply", file=out)
            else:
                mine.append(r)
        current[key] = mine
        print(f"project {key}: {len(mine)} repo(s) get its rules"
              + (f"; {len(missing)} registered but not cloned" if missing else ""), file=out)
    before = {p for p, rs in load(install_root).items() if rs}
    write(install_root, current)
    if {p for p, rs in current.items() if rs} != before:
        # Host settings allow reads of mapped projects (local environment); they are rendered
        # by install, which runs only from a source checkout.
        print("NOTE    the mapped projects changed: run `install --user` (or `init`) from the loome "
              "checkout to update the hosts' read access to them; doctor lists it until then", file=out)
    return status


def problems(install_root: Path) -> list[str]:
    """For doctor: map entries that no longer match the projects' registries."""
    out = []
    mapped = load(install_root)
    for project, members in sorted(mapped.items()):
        p = Path(project)
        others = {r for q, rs in mapped.items() if q != project for r in rs}
        if not (p / CONFIG_DIR).is_dir():
            out.append(f"repos map: project {project} is gone or has no .loome/config/ "
                       "(run: loome repos sync)")
            continue
        present, _missing = wanted(p)
        want = {r for r in present if not (Path(r) / CONFIG_DIR).is_dir() and r not in others}
        for r in sorted(want - set(members)):
            out.append(f"repos map: {r} is registered in {project} but not mapped; sessions "
                       f"there miss the project rules (run: loome repos sync --project {project})")
        for r in sorted(set(members) - want):
            out.append(f"repos map: {r} is mapped to {project} but no longer registered or "
                       f"cloned (run: loome repos sync --project {project})")
    return out
