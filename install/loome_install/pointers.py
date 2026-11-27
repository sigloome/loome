"""Host pointers: the only writes loome makes outside its install root.

Pointers are stateless. They are never recorded in the ledger; every run
recomputes them from the declarations (`pointers.json` in adapter and format
packages) plus the scope, and finds the existing ones on disk by their
target or marker:

  symlink         a symlink in a declared skills dir whose target lies inside
                  the install root (expanded from the `skill-links` spec)
  json-list-item  an item inside a list in a JSON file: with "match": "value"
                  (default) the item equals a declared value; with
                  "match": "command" any item whose "command" string runs
                  something inside the install root (e.g. a hook entry)
  git-config      a local git config key whose value is a declared value
  gitignore-line  the `/.loome/local/` line directly under the `# loome` marker

Install removes the pointers it finds that are no longer desired and writes
the missing ones; uninstall removes every pointer it finds.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from .common import (
    INSTALLED_GROUPS,
    LoomeError,
    Scope,
    dump_json,
    git,
    is_excluded,
    is_ignored,
    rmdir_empty,
    write_atomic,
)

MARKER = "# loome"
LOCAL_IGNORE_LINE = "/.loome/local/"
LOCAL_PROBE = ".loome/local/.probe"
SCOPES = ("user", "repo")


# --- declarations -----------------------------------------------------------


def load_specs(tree: Path, scope: Scope) -> list[dict]:
    """Pointer specs declared in a source tree or an install root, for scope."""
    out = []
    if not tree.is_dir():
        return out
    for group in INSTALLED_GROUPS:
        for path in sorted((tree / group).rglob("pointers.json")):
            rel = path.relative_to(tree)
            if is_excluded(rel):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise LoomeError(f"{rel}: {exc}") from exc
            for spec in data.get("pointers", []):
                if scope.kind in spec.get("scopes", list(SCOPES)):
                    out.append(dict(spec, declared_by=rel.parent.as_posix()))
    return out


def skills_in(tree: Path) -> list[str]:
    """Skill directories (relative to tree) found in the installed groups."""
    found = []
    for group in INSTALLED_GROUPS:
        for path in sorted((tree / group).rglob("SKILL.md")):
            rel = path.relative_to(tree)
            if not is_excluded(rel):
                found.append(rel.parent.as_posix())
    names = [Path(s).name for s in found]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise LoomeError(f"duplicate skill names: {', '.join(dupes)}")
    return found


def _expand_value(value, scope: Scope):
    if isinstance(value, str):
        return value.replace("{loome}", scope.ref)
    if isinstance(value, list):
        return [_expand_value(v, scope) for v in value]
    if isinstance(value, dict):
        return {k: _expand_value(v, scope) for k, v in value.items()}
    return value


def _command_pattern(scope: Scope) -> re.Pattern:
    """Matches a command that refers to a path inside this install root."""
    refs = [re.escape(str(scope.root) + "/")]
    if scope.kind == "user":
        refs += [re.escape("~/.loome/"), re.escape("$HOME/.loome/"), re.escape("${HOME}/.loome/")]
    else:
        # A repo-relative .loome/ path that is not part of ~/.loome/ or $HOME/.loome/.
        refs.append(r"(?:^|[\s\"'=])\.loome/")
    return re.compile("|".join(refs))


def _commands(item) -> list[str]:
    """Every string stored under a "command" key, at any depth."""
    out = []
    if isinstance(item, dict):
        for k, v in item.items():
            if k == "command" and isinstance(v, str):
                out.append(v)
            else:
                out.extend(_commands(v))
    elif isinstance(item, list):
        for v in item:
            out.extend(_commands(v))
    return out


def desired(tree: Path, scope: Scope, found: list[dict]) -> list[dict]:
    """Pointers that tree (source or install root) wants for scope.

    `found` is what discover() returned; it decides whether loome's own
    ignore line is still needed when another rule already ignores local/.
    """
    out = []
    skills = skills_in(tree)
    for spec in load_specs(tree, scope):
        kind = spec.get("kind")
        if kind == "skill-links":
            for skill in skills:
                link = f"{spec['dir'].rstrip('/')}/{Path(skill).name}"
                target = os.path.relpath(scope.root / skill, (scope.host / link).parent)
                out.append({"kind": "symlink", "path": link, "target": target})
        elif kind == "json-list-item":
            out.append({"kind": kind, "file": spec["file"], "path": list(spec["path"]),
                        "value": _expand_value(spec["value"], scope)})
        elif kind == "git-config":
            out.append({"kind": kind, "key": spec["key"],
                        "value": _expand_value(spec["value"], scope)})
        else:
            raise LoomeError(f"{spec['declared_by']}: unknown pointer kind {kind!r}")
    if scope.kind == "repo":
        ours = any(r["kind"] == "gitignore-line" for r in found)
        if ours or not is_ignored(scope.host, LOCAL_PROBE):
            out.append({"kind": "gitignore-line", "file": ".gitignore", "line": LOCAL_IGNORE_LINE})
    seen = set()
    for rec in out:
        k = key(rec)
        if k in seen:
            raise LoomeError(f"pointer declared twice: {describe(rec)}")
        seen.add(k)
    return out


def key(rec: dict) -> tuple:
    return tuple(sorted((k, json.dumps(v, sort_keys=True)) for k, v in rec.items()))


# --- discovery --------------------------------------------------------------


def discover(scope: Scope, trees: list[Path]) -> list[dict]:
    """Pointers on disk that belong to this install, found without a ledger."""
    specs = [s for t in trees for s in load_specs(t, scope)]
    found = []
    seen = set()

    def add(rec):
        k = key(rec)
        if k not in seen:
            seen.add(k)
            found.append(rec)

    for d in sorted({s["dir"].rstrip("/") for s in specs if s.get("kind") == "skill-links"}):
        base = scope.host / d
        if not base.is_dir() or base.is_symlink():
            continue
        for entry in sorted(base.iterdir()):
            if entry.is_symlink() and _inside(scope.root, entry.parent, os.readlink(entry)):
                add({"kind": "symlink", "path": f"{d}/{entry.name}",
                     "target": os.readlink(entry)})

    json_values: dict[tuple, set] = {}
    by_command: set[tuple] = set()
    for s in specs:
        if s.get("kind") == "json-list-item":
            loc = (s["file"], tuple(s["path"]))
            json_values.setdefault(loc, set()).add(
                json.dumps(_expand_value(s["value"], scope), sort_keys=True))
            if s.get("match", "value") == "command":
                by_command.add(loc)
            elif s.get("match", "value") != "value":
                raise LoomeError(f"{s['declared_by']}: unknown match {s['match']!r}")
    pattern = _command_pattern(scope)
    for (file, path), values in sorted(json_values.items()):
        try:
            lst = _json_list(_read_json(scope.host / file), list(path), create=False)
        except ValueError:
            continue
        for item in lst or []:
            if json.dumps(item, sort_keys=True) in values or (
                (file, path) in by_command and any(pattern.search(c) for c in _commands(item))
            ):
                add({"kind": "json-list-item", "file": file, "path": list(path), "value": item})

    git_values: dict[str, set] = {}
    for s in specs:
        if s.get("kind") == "git-config":
            git_values.setdefault(s["key"], set()).add(_expand_value(s["value"], scope))
    for k, values in sorted(git_values.items()):
        current = git_config_get(scope.host, k)
        if current in values:
            add({"kind": "git-config", "key": k, "value": current})

    if scope.kind == "repo" and _has_ignore_block(scope.host / ".gitignore"):
        add({"kind": "gitignore-line", "file": ".gitignore", "line": LOCAL_IGNORE_LINE})
    return found


def _inside(root: Path, link_dir: Path, target: str) -> bool:
    resolved = Path(os.path.normpath(link_dir / target))
    return resolved == root or root in resolved.parents


def _has_ignore_block(path: Path) -> bool:
    if not path.is_file():
        return False
    lines = path.read_text(encoding="utf-8").splitlines()
    return any(a == MARKER and b == LOCAL_IGNORE_LINE for a, b in zip(lines, lines[1:]))


# --- planning ---------------------------------------------------------------


def freed_slots(removes: list[dict]) -> set:
    """Locations that will be free once `removes` are applied."""
    out = set()
    for r in removes:
        if r["kind"] == "symlink":
            out.add(("symlink", r["path"]))
        elif r["kind"] == "git-config":
            out.add(("git-config", r["key"]))
    return out


def blocker(scope: Scope, rec: dict, freed: set) -> str | None:
    """Why rec cannot be written, or None."""
    host = scope.host
    kind = rec["kind"]
    if kind == "symlink":
        cur = host
        for part in Path(rec["path"]).parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                return f"{rec['path']}: parent {cur.relative_to(host)} is a symlink"
        path = host / rec["path"]
        if (path.is_symlink() or path.exists()) and ("symlink", rec["path"]) not in freed:
            what = f"symlink to {os.readlink(path)}" if path.is_symlink() else "a file or directory"
            return f"{rec['path']}: already exists ({what})"
        return None
    if kind == "json-list-item":
        try:
            _json_list(_read_json(host / rec["file"]), rec["path"], create=False)
        except ValueError as exc:
            return f"{rec['file']}: {exc}"
        return None
    if kind == "git-config":
        current = git_config_get(host, rec["key"])
        if current is not None and ("git-config", rec["key"]) not in freed:
            return f"git config {rec['key']} is already {current!r}"
        if rec["key"] == "core.hooksPath" and current is None:
            existing = _active_default_hooks(host)
            if existing:
                return ("core.hooksPath would disable existing hooks in .git/hooks: "
                        + ", ".join(existing))
        return None
    return None


# --- applying ---------------------------------------------------------------


def apply(scope: Scope, rec: dict) -> None:
    host = scope.host
    kind = rec["kind"]
    if kind == "symlink":
        path = host / rec["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(rec["target"], path)
    elif kind == "json-list-item":
        file = host / rec["file"]
        data = _read_json(file)
        _json_list(data, rec["path"], create=True).append(rec["value"])
        write_atomic(file, dump_json(data))
    elif kind == "git-config":
        git(host, "config", "--local", rec["key"], rec["value"])
    elif kind == "gitignore-line":
        file = host / rec["file"]
        text = file.read_text(encoding="utf-8") if file.exists() else ""
        if text and not text.endswith("\n"):
            text += "\n"
        if text:
            text += "\n"
        text += f"{MARKER}\n{rec['line']}\n"
        write_atomic(file, text.encode("utf-8"))


def remove(scope: Scope, rec: dict) -> None:
    host = scope.host
    kind = rec["kind"]
    if kind == "symlink":
        path = host / rec["path"]
        if path.is_symlink():
            path.unlink()
            rmdir_empty(path.parent, host)
    elif kind == "json-list-item":
        file = host / rec["file"]
        data = _read_json(file)
        lst = _json_list(data, rec["path"], create=False)
        if lst is not None:
            lst[:] = [v for v in lst if v != rec["value"]]
            _prune_empty(data, rec["path"])
            if data:
                write_atomic(file, dump_json(data))
            else:
                file.unlink()
                rmdir_empty(file.parent, host)
    elif kind == "git-config":
        git(host, "config", "--local", "--unset", rec["key"], check=False)
    elif kind == "gitignore-line":
        file = host / rec["file"]
        lines = file.read_text(encoding="utf-8").splitlines()
        out, i = [], 0
        while i < len(lines):
            if lines[i] == MARKER and i + 1 < len(lines) and lines[i + 1] == rec["line"]:
                i += 2
                continue
            out.append(lines[i])
            i += 1
        while out and out[-1] == "":
            out.pop()
        write_atomic(file, ("\n".join(out) + "\n" if out else "").encode("utf-8"))


def describe(rec: dict) -> str:
    kind = rec["kind"]
    if kind == "symlink":
        return f"symlink {rec['path']} -> {rec['target']}"
    if kind == "json-list-item":
        shown = rec["value"] if isinstance(rec["value"], str) else json.dumps(rec["value"])
        if len(shown) > 80:
            shown = shown[:77] + "..."
        return f"{rec['file']} {'.'.join(rec['path'])} item {shown!r}"
    if kind == "git-config":
        return f"git config {rec['key']}={rec['value']}"
    if kind == "gitignore-line":
        return f"{rec['file']}: {MARKER} / {rec['line']}"
    return kind


def problem(scope: Scope, rec: dict) -> str | None:
    """A present pointer that is broken (dangling symlink)."""
    if rec["kind"] == "symlink" and not (scope.host / rec["path"]).exists():
        return f"{rec['path']}: dangling symlink -> {rec['target']}"
    return None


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


def git_config_get(repo: Path, key_: str) -> str | None:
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
