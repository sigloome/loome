"""Pointers: the only writes loome makes outside .loome/.

Adapters and shared formats declare pointers in a `pointers.json` at their
package root. install/ implements a small set of generic record kinds:

  symlink         a relative symlink (expanded from the `skill-links` spec)
  json-list-item  one value kept in a list inside a JSON file
  git-config      one key in the repository's local git config
  gitignore-line  one line in the root .gitignore (written by install itself)

Every record carries `written`: true when loome created it, false when the
desired state already existed. Removal only undoes records loome wrote.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .common import LoomeError, dump_json, git, is_ignored, write_atomic

GITIGNORE_COMMENT = "# loome: machine-local state, never committed"
LOCAL_IGNORE_LINE = "/.loome/local/"
LOCAL_PROBE = ".loome/local/.probe"


def key(rec: dict) -> tuple:
    kind = rec["kind"]
    if kind == "symlink":
        return (kind, rec["path"])
    if kind == "json-list-item":
        return (kind, rec["file"], tuple(rec["path"]), json.dumps(rec["value"]))
    if kind == "git-config":
        return (kind, rec["key"])
    if kind == "gitignore-line":
        return (kind, rec["file"], rec["line"])
    raise LoomeError(f"unknown pointer kind {kind!r}")


def expand(spec: dict, declared_by: str, skills: list[str]) -> list[dict]:
    """Turn a declared spec into concrete records (without `written`)."""
    kind = spec.get("kind")
    if kind == "skill-links":
        out = []
        for skill_rel in skills:  # e.g. ".loome/core/skills/loome-doctor"
            name = Path(skill_rel).name
            link = f"{spec['dir'].rstrip('/')}/{name}"
            target = os.path.relpath(skill_rel, Path(link).parent)
            out.append(
                {"kind": "symlink", "path": link, "target": target, "declared_by": declared_by}
            )
        return out
    if kind == "json-list-item":
        return [
            {
                "kind": kind,
                "file": spec["file"],
                "path": list(spec["path"]),
                "value": spec["value"],
                "declared_by": declared_by,
            }
        ]
    if kind == "git-config":
        return [
            {"kind": kind, "key": spec["key"], "value": spec["value"], "declared_by": declared_by}
        ]
    raise LoomeError(f"{declared_by}: unknown pointer kind {kind!r}")


def local_ignore_record() -> dict:
    return {
        "kind": "gitignore-line",
        "file": ".gitignore",
        "line": LOCAL_IGNORE_LINE,
        "declared_by": "install",
    }


# --- planning ---------------------------------------------------------------
# plan() returns (action, detail): action is "ok", "write" or "conflict".


def plan(repo: Path, rec: dict, old: dict | None) -> tuple[str, str]:
    return _PLANNERS[rec["kind"]](repo, rec, old)


def _plan_symlink(repo, rec, old):
    path = repo / rec["path"]
    if _has_symlinked_parent(repo, rec["path"]):
        return "conflict", f"{rec['path']}: a parent directory is a symlink"
    if path.is_symlink():
        current = os.readlink(path)
        if current == rec["target"]:
            return "ok", ""
        if old and old.get("written") and current == old.get("target"):
            return "write", f"retarget {rec['path']} -> {rec['target']}"
        return "conflict", f"{rec['path']}: symlink points to {current}, not {rec['target']}"
    if path.exists():
        return "conflict", f"{rec['path']}: exists and is not a symlink"
    return "write", f"link {rec['path']} -> {rec['target']}"


def _plan_json(repo, rec, old):
    try:
        data = _read_json(repo / rec["file"])
        lst = _json_list(data, rec["path"], create=False)
    except ValueError as exc:
        return "conflict", f"{rec['file']}: {exc}"
    if lst is not None and rec["value"] in lst:
        return "ok", ""
    return "write", f"add {rec['value']!r} to {rec['file']} {'.'.join(rec['path'])}"


def _plan_git_config(repo, rec, old):
    current = _git_config_get(repo, rec["key"])
    if current == rec["value"]:
        return "ok", ""
    if current is None:
        if rec["key"] == "core.hooksPath":
            existing = _active_default_hooks(repo)
            if existing:
                return "conflict", (
                    "core.hooksPath would disable existing hooks in .git/hooks: "
                    + ", ".join(existing)
                )
        return "write", f"git config {rec['key']} {rec['value']}"
    if old and old.get("written") and current == old.get("value"):
        return "write", f"git config {rec['key']} {rec['value']} (was {current})"
    return "conflict", f"git config {rec['key']} is already {current!r}"


def _plan_gitignore(repo, rec, old):
    if is_ignored(repo, LOCAL_PROBE):
        return "ok", ""
    return "write", f"append {rec['line']} to {rec['file']}"


_PLANNERS = {
    "symlink": _plan_symlink,
    "json-list-item": _plan_json,
    "git-config": _plan_git_config,
    "gitignore-line": _plan_gitignore,
}


# --- applying ---------------------------------------------------------------


def apply(repo: Path, rec: dict) -> None:
    kind = rec["kind"]
    if kind == "symlink":
        path = repo / rec["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            path.unlink()
        os.symlink(rec["target"], path)
    elif kind == "json-list-item":
        file = repo / rec["file"]
        data = _read_json(file)
        lst = _json_list(data, rec["path"], create=True)
        lst.append(rec["value"])
        write_atomic(file, dump_json(data))
    elif kind == "git-config":
        git(repo, "config", "--local", rec["key"], rec["value"])
    elif kind == "gitignore-line":
        file = repo / rec["file"]
        text = file.read_text(encoding="utf-8") if file.exists() else ""
        if text and not text.endswith("\n"):
            text += "\n"
        if text:
            text += "\n"
        text += f"{GITIGNORE_COMMENT}\n{rec['line']}\n"
        write_atomic(file, text.encode("utf-8"))


def remove(repo: Path, rec: dict) -> str | None:
    """Undo a record loome wrote. Returns a note when something was left alone."""
    if not rec.get("written"):
        return None
    kind = rec["kind"]
    if kind == "symlink":
        path = repo / rec["path"]
        if path.is_symlink() and os.readlink(path) == rec["target"]:
            path.unlink()
            _rmdir_empty(path.parent, repo)
            return None
        if path.is_symlink() or path.exists():
            return f"{rec['path']}: changed since install, left in place"
        return None
    if kind == "json-list-item":
        file = repo / rec["file"]
        try:
            data = _read_json(file)
            lst = _json_list(data, rec["path"], create=False)
        except ValueError as exc:
            return f"{rec['file']}: {exc}; entry left in place"
        if lst is not None and rec["value"] in lst:
            lst.remove(rec["value"])
            _prune_empty(data, rec["path"])
            if data:
                write_atomic(file, dump_json(data))
            else:
                file.unlink()
                _rmdir_empty(file.parent, repo)
        return None
    if kind == "git-config":
        current = _git_config_get(repo, rec["key"])
        if current == rec["value"]:
            git(repo, "config", "--local", "--unset", rec["key"])
        elif current is not None:
            return f"git config {rec['key']} changed to {current!r}, left in place"
        return None
    if kind == "gitignore-line":
        file = repo / rec["file"]
        if not file.exists():
            return None
        lines = file.read_text(encoding="utf-8").splitlines()
        out = [ln for ln in lines if ln not in (rec["line"], GITIGNORE_COMMENT)]
        while out and out[-1] == "":
            out.pop()
        write_atomic(file, ("\n".join(out) + "\n" if out else "").encode("utf-8"))
        return None
    return None


# --- checking ---------------------------------------------------------------


def check(repo: Path, rec: dict) -> str | None:
    """Return a problem description, or None when the pointer is in place."""
    kind = rec["kind"]
    if kind == "symlink":
        path = repo / rec["path"]
        if not path.is_symlink():
            return f"{rec['path']}: symlink missing"
        if os.readlink(path) != rec["target"]:
            return f"{rec['path']}: points to {os.readlink(path)}, expected {rec['target']}"
        if not path.exists():
            return f"{rec['path']}: dangling symlink -> {rec['target']}"
        return None
    if kind == "json-list-item":
        try:
            lst = _json_list(_read_json(repo / rec["file"]), rec["path"], create=False)
        except ValueError as exc:
            return f"{rec['file']}: {exc}"
        if lst is None or rec["value"] not in lst:
            return f"{rec['file']}: {'.'.join(rec['path'])} lacks {rec['value']!r}"
        return None
    if kind == "git-config":
        current = _git_config_get(repo, rec["key"])
        if current != rec["value"]:
            return f"git config {rec['key']} is {current!r}, expected {rec['value']!r}"
        return None
    if kind == "gitignore-line":
        if not is_ignored(repo, LOCAL_PROBE):
            return ".loome/local/ is not git-ignored"
        return None
    return f"unknown pointer kind {kind!r}"


def describe(rec: dict) -> str:
    kind = rec["kind"]
    if kind == "symlink":
        return f"symlink {rec['path']} -> {rec['target']}"
    if kind == "json-list-item":
        return f"{rec['file']} {'.'.join(rec['path'])} += {rec['value']!r}"
    if kind == "git-config":
        return f"git config {rec['key']}={rec['value']}"
    if kind == "gitignore-line":
        return f"{rec['file']}: {rec['line']}"
    return kind


# --- helpers ----------------------------------------------------------------


def _read_json(path: Path):
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except ValueError as exc:
        raise ValueError(f"invalid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError("top level is not an object")
    return data


def _json_list(data: dict, path: list, create: bool):
    node = data
    for i, part in enumerate(path):
        last = i == len(path) - 1
        if part not in node:
            if not create:
                return None
            node[part] = [] if last else {}
        node = node[part]
        if last and not isinstance(node, list):
            raise ValueError(f"{'.'.join(path)} is not a list")
        if not last and not isinstance(node, dict):
            raise ValueError(f"{'.'.join(path[: i + 1])} is not an object")
    return node


def _prune_empty(data: dict, path: list) -> None:
    # Drop containers left empty by a removal, deepest first.
    for depth in range(len(path), 0, -1):
        parent = data
        for part in path[: depth - 1]:
            parent = parent.get(part, {})
        name = path[depth - 1]
        if name in parent and parent[name] in ([], {}):
            del parent[name]
        else:
            break


def _git_config_get(repo: Path, key_: str) -> str | None:
    proc = git(repo, "config", "--local", "--get", key_, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def _active_default_hooks(repo: Path) -> list[str]:
    proc = git(repo, "rev-parse", "--git-path", "hooks", check=False)
    if proc.returncode != 0:
        return []
    hooks = Path(proc.stdout.strip())
    if not hooks.is_absolute():
        hooks = repo / hooks
    if not hooks.is_dir():
        return []
    return sorted(p.name for p in hooks.iterdir() if p.is_file() and not p.name.endswith(".sample"))


def _has_symlinked_parent(repo: Path, rel: str) -> bool:
    cur = repo
    for part in Path(rel).parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _rmdir_empty(path: Path, stop: Path) -> None:
    while path != stop and stop in path.parents and path.is_dir() and not any(path.iterdir()):
        path.rmdir()
        path = path.parent
