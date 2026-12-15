"""loome repos: which project a business repo belongs to, so sessions there get the project's rules.

A project repo (one with a committed `.loome/config/`) names its business repos in its repository
registry (`paths.repositories` in `.loome/config/project.json`, default `project/repositories.md`):
table rows with a clone URL link and a sibling path in backticks (`../name`). `loome repos sync`
turns that into a machine-level map in the user install, `<install>/local/repos.json`:

    {"generated_by": "loome repos sync", "projects": {"<project root>": ["<repo root>", ...]}}

The session-start hook (core/hooks/session_rules.py) and the delivery config lookup
(core/delivery-workflow/config.py) read it: a repo without its own `.loome/config/` that the map
lists gets that project's rules and project config. Nothing is written into the business repos.
Standard library only. The default reader tolerates bad state for session hooks.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from . import projectcfg

GENERATED = "loome repos sync"
MAP_REL = Path("local") / "repos.json"
REGISTRY = "project/repositories.md"
CONFIG_DIR = Path(".loome") / "config"

_ROW_URL = re.compile(r"\]\(((?:https?|ssh|git|file)://[^)\s]+|git@[^)\s]+|/[^)\s]+)\)")
_CELL_PATH = re.compile(r"^`((?:\.\./)+[^`\s]+?)/?`$")
_SKIP_SECTION = re.compile(r"(依赖|dependenc|第三方|third[\s-]?party)", re.IGNORECASE)


def _toplevel(path: Path) -> Path | None:
    try:
        p = subprocess.run(["git", "-C", str(path), "-c", "core.fsmonitor=false",
                            "-c", "core.hooksPath=/dev/null", "-c", "diff.external=",
                            "-c", "core.pager=cat", "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(p.stdout.strip()).resolve() if p.returncode == 0 and p.stdout.strip() else None


def is_repo_root(path: Path) -> bool:
    return path.is_dir() and _toplevel(path) == path.resolve()


def has_config(project: Path, install_root: Path | None = None) -> bool:
    """A project repo: a committed `.loome/config/`, or a config in its central place."""
    return projectcfg.has_config(project, install_root)


def registry_path(project: Path) -> Path:
    """The repository registry; `paths.repositories` resolves against the project root."""
    rel = REGISTRY
    found = projectcfg.project_config(project)
    cfg_dir = found.config_dir if found else project / CONFIG_DIR
    try:
        cfg = json.loads((cfg_dir / "project.json").read_text(encoding="utf-8"))
        rel = ((cfg.get("paths") or {}).get("repositories")) or REGISTRY
    except (OSError, ValueError, AttributeError):
        pass
    return project / rel


OPT_OUT = "loome-rules: off"
CLONE_OPT_OUT = "loome-clone: off"


def registry(project: Path) -> list[tuple[str, str]]:
    """(clone URL, sibling path) per registry row eligible for cloning/syncing."""
    return [(u, p) for u, p, _off, clone_off in registry_entries(project) if not clone_off]


def is_loome_checkout(path: Path) -> bool:
    """loome's own source checkout: it has its own AGENTS.md, so the team rules stay out."""
    return (path / "install" / "loome.py").is_file() and (path / "core" / "router.md").is_file()


def _table_cells(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [c.strip() for c in stripped.split("|")]


def registry_entries(project: Path) -> list[tuple[str, str, bool, bool]]:
    """(clone URL, sibling path, rules_off, clone_off) per business/discovered registry row.

    Skips tables under third-party or dependency sections (e.g. `## 第三方仓库`, `## 依赖仓库`,
    `## Dependencies`, `## Third-party`) and requires a dedicated path cell holding only a
    backticked relative path (`` `../name` ``), so prose notes mentioning `.gitmodules` paths
    are never misread as business repos. Honours `loome-rules: off` and `loome-clone: off`.
    """
    try:
        text = registry_path(project).read_text(encoding="utf-8")
    except OSError:
        return []
    out: list[tuple[str, str, bool, bool]] = []
    skip_level: int | None = None
    for line in text.splitlines():
        s = line.lstrip()
        if s.startswith("#"):
            level = len(s) - len(s.lstrip("#"))
            if skip_level is None or level <= skip_level:
                skip_level = level if _SKIP_SECTION.search(s) else None
            continue
        if skip_level is not None or not s.startswith("|"):
            continue
        cells = _table_cells(line)
        u = _ROW_URL.search(line)
        if u and u.group(1).startswith("/") and not Path(u.group(1)).is_dir():
            u = None  # a link to a document by absolute path, not a local clone source
        p = next((m for cell in cells if (m := _CELL_PATH.match(cell))), None)
        if u and p:
            rel = p.group(1)
            parts = Path(rel).parts
            i = 0
            while i < len(parts) and parts[i] == "..":
                i += 1
            if i == 0 or i == len(parts) or ".." in parts[i:]:
                continue
            if all((u.group(1), rel) != (a, b) for a, b, _, _ in out):
                out.append((u.group(1), rel, OPT_OUT in line, CLONE_OPT_OUT in line))
    return out


def registry_rows(project: Path) -> list[tuple[str, str, bool]]:
    """(clone URL, sibling path, opted out) per registry row that names both. A row whose text
    holds `loome-rules: off` (in any cell) keeps its repo out of `repos sync`."""
    return [(u, p, rules_off) for u, p, rules_off, _clone_off in registry_entries(project)]


def _sanitize_url(url: str) -> str:
    """Drop embedded credentials from URLs before writing docs.
    For HTTP(S)/FTP strip all userinfo; for SSH keep `user@` and drop only `:password`."""
    if "://" not in url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if "@" not in parts.netloc:
        return url
    userinfo, host = parts.netloc.rsplit("@", 1)
    if parts.scheme.lower() in ("ssh", "git+ssh"):
        user = userinfo.split(":", 1)[0]
        netloc = f"{user}@{host}" if user else host
    else:
        netloc = host
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _safe_git_stdout(path: Path, *args: str) -> str:
    try:
        p = subprocess.run(["git", "-C", str(path), "-c", "core.fsmonitor=false",
                            "-c", "core.hooksPath=/dev/null", "-c", "diff.external=",
                            "-c", "core.pager=cat", *args],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def discover(folders: list[Path], project: Path, exclude: set[Path] | None = None,
             instruction_files: tuple[str, ...] = ("AGENTS.md",)) -> list[dict]:
    """Find unregistered git repositories in `folders` (each folder itself and its immediate
    subdirectories). Excludes the project repo (and anything nested inside it), loome
    checkouts, repos with their own `.loome/config/`, paths in `exclude`, and repos already
    in the project's registry."""
    proj = project.resolve()
    skip = {proj} | {p.resolve() for p in (exclude or set()) if p is not None}
    for _url, rel, _off in registry_rows(proj):
        skip.add((proj / rel).resolve())
    seen: set[Path] = set()
    found: list[dict] = []
    for folder in folders:
        base = folder.expanduser().resolve()
        if not base.is_dir():
            continue
        cands = [base] if is_repo_root(base) else []
        try:
            cands += sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith("."))
        except OSError:
            continue
        for cand in cands:
            res = cand.resolve()
            if res in skip or res in seen or proj in res.parents or not is_repo_root(res):
                continue
            if is_loome_checkout(res) or has_config(res):
                continue
            seen.add(res)
            rel = os.path.relpath(str(res), str(proj)).replace(os.sep, "/")
            if not rel.startswith("../"):
                continue
            url = _sanitize_url(_safe_git_stdout(res, "remote", "get-url", "origin")) or str(res)
            branch = _safe_git_stdout(res, "symbolic-ref", "--short", "HEAD") or "main"
            rules = [n for n in instruction_files if (res / n).is_file()]
            found.append({"name": res.name, "path": str(res), "rel": rel, "url": url,
                          "branch": branch, "rules": rules})
    return sorted(found, key=lambda d: (d["name"].lower(), d["path"]))


DISCOVERED_HEADING = "## Discovered repositories"


def register(project: Path, entries: list[dict]) -> tuple[Path, list[dict]]:
    """Append discovered repositories to the project's repository registry (idempotent).
    Returns (registry file path, newly added entries)."""
    proj = project.resolve()
    path = registry_path(proj)
    existing = {(proj / rel).resolve() for _u, rel, _off in registry_rows(proj)}
    added = []
    rows = []
    for e in entries:
        res = Path(e["path"]).resolve()
        rel = e["rel"]
        if res in existing or proj in res.parents or not rel.startswith("../"):
            continue
        added.append(e)
        notes = ", ".join(e.get("rules") or []) or "discovered at init"
        rows.append(f"| [{e['name']}]({e['url']}) | `{rel}` | {e.get('branch') or 'main'} | {notes} |")
    if not added:
        return path, []
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        body = ("# Repositories\n\n"
                "| Repo | Path | Default branch | Notes |\n"
                "| --- | --- | --- | --- |\n"
                + "\n".join(rows) + "\n")
        path.write_text(body, encoding="utf-8")
    else:
        text = path.read_text(encoding="utf-8")
        if text and not text.endswith("\n"):
            text += "\n"
        lines = text.splitlines(keepends=True)
        idx = next((i for i, ln in enumerate(lines) if ln.strip() == DISCOVERED_HEADING), None)
        if idx is not None:
            insert_at = idx + 1
            while insert_at < len(lines) and not lines[insert_at].startswith("## "):
                insert_at += 1
            while insert_at > idx + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines[insert_at:insert_at] = [r + "\n" for r in rows]
            body = "".join(lines)
        else:
            body = (text + f"\n{DISCOVERED_HEADING}\n\n"
                    "| Repo | Path | Default branch | Notes |\n"
                    "| --- | --- | --- | --- |\n"
                    + "\n".join(rows) + "\n")
        path.write_text(body, encoding="utf-8")
    return path, added


def load(install_root: Path, *, strict: bool = False) -> dict:
    """Read registered projects. An absent map is empty. Strict callers need to detect damaged maps."""
    path = install_root / MAP_REL
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if strict and path.is_symlink():
            raise
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        if strict:
            raise ValueError("invalid projects map")
        return {}
    valid = {str(k): [str(r) for r in v if isinstance(r, str)]
             for k, v in projects.items() if isinstance(v, list)}
    if strict and valid != projects:
        raise ValueError("invalid project members")
    return valid


def project_for(install_root: Path, repo_root: Path) -> Path | None:
    """The project whose registry lists repo_root, when repo_root has no project config of its own."""
    return projectcfg.mapped_project(repo_root, install_root)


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
        if top is None or not has_config(top, install_root):
            print(f"loome repos: {project} is not a project repo (no .loome/config/ at its root and none in its central place)", file=out)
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
        if not has_config(proj, install_root):
            print(f"dropped {key}: no longer a project repo", file=out)
            continue
        present, missing = wanted(proj)
        taken = {r: p for p, rs in current.items() for r in rs}
        mine = []
        for r in present:
            if r in taken:
                print(f"CONFLICT {r}: already belongs to {taken[r]}; left there", file=out)
                status = 1
            elif has_config(Path(r), install_root):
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
        if not has_config(p, install_root):
            out.append(f"repos map: project {project} is gone or has no .loome/config/ "
                       "(run: loome repos sync)")
            continue
        present, _missing = wanted(p)
        want = {r for r in present if not has_config(Path(r), install_root) and r not in others}
        for r in sorted(want - set(members)):
            out.append(f"repos map: {r} is registered in {project} but not mapped; sessions "
                       f"there miss the project rules (run: loome repos sync --project {project})")
        for r in sorted(set(members) - want):
            out.append(f"repos map: {r} is mapped to {project} but no longer registered or "
                       f"cloned (run: loome repos sync --project {project})")
    return out
