"""git side of the data store merge (core/store): clone-local driver setup and report location.

Everything written here is clone-local: `git config --local` and a marked
block in `.git/info/attributes`. Tracked files are never touched, per the
retention rule for repos the user doesn't control. Standard library only.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

DRIVER = "loome-data"
BEGIN = "# >>> loome data merge (managed by loome; do not edit) >>>"
END = "# <<< loome data merge <<<"
DEFAULT_PATTERNS = ("*.loome.db", "*.loome.jsonl")


class GitError(Exception):
    pass


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc


def work_tree(path: Path) -> tuple[Path, Path] | None:
    """(top level, common git dir) of the work tree holding `path`, or None."""
    anchor = path if path.is_dir() else path.parent
    if not anchor.exists():
        return None
    top = _git(anchor, "rev-parse", "--show-toplevel", check=False)
    if top.returncode != 0:
        return None
    common = _git(anchor, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(top.stdout.strip()).resolve(), Path(common.stdout.strip()).resolve()


def report_dir(target: Path, in_driver: bool) -> Path:
    """Inside a work tree, reports go under the git dir so nothing untracked lands in the repo."""
    tree = work_tree(Path.cwd() if in_driver else target)
    if tree:
        top, common = tree
        resolved = target.resolve()
        if in_driver or resolved == top or top in resolved.parents:
            return common / "loome" / "merge-reports"
    return target.parent / "merge-reports"


def setup(repo: Path, driver_cmd: str, patterns: list[str] | None = None, remove: bool = False) -> dict:
    tree = work_tree(repo)
    if not tree:
        raise GitError(f"not inside a git work tree: {repo}")
    top, _ = tree
    attrs = Path(_git(top, "rev-parse", "--path-format=absolute", "--git-path", "info/attributes")
                 .stdout.strip())
    text = attrs.read_text(encoding="utf-8") if attrs.is_file() else ""
    kept = _strip_block(text)
    if remove:
        removed = _git(top, "config", "--local", "--remove-section", f"merge.{DRIVER}",
                       check=False).returncode == 0
        if kept != text:
            _write(attrs, kept)
            removed = True
        return {"repo": str(top), "removed": removed, "attributes": str(attrs)}
    pats = list(patterns or DEFAULT_PATTERNS)
    # A JSONL export is text and diffs line by line; a database file is binary.
    lines = [BEGIN] + [f"{p} merge={DRIVER}" if p.endswith(".jsonl") else f"{p} -diff -text merge={DRIVER}"
                       for p in pats] + [END]
    block = "\n".join(lines) + "\n"
    sep = "" if not kept or kept.endswith("\n") else "\n"
    _write(attrs, kept + sep + block)
    _git(top, "config", "--local", f"merge.{DRIVER}.name", "loome data store merge")
    _git(top, "config", "--local", f"merge.{DRIVER}.driver", driver_cmd)
    return {"repo": str(top), "attributes": str(attrs), "patterns": pats, "driver": driver_cmd}


def _strip_block(text: str) -> str:
    out, inside = [], False
    for line in text.splitlines(keepends=True):
        if line.rstrip("\n") == BEGIN:
            inside = True
            continue
        if inside:
            if line.rstrip("\n") == END:
                inside = False
            continue
        out.append(line)
    return "".join(out)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".loome-tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
