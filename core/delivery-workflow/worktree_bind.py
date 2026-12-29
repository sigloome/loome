"""Worktree <-> work item binding and external manual task adoption.

Standard library only; zero hardcoded tool names.
- Stores canonical worktree bindings under `<state-root>/data/worktree_bindings.json` (0600, flocked).
- Dynamically invokes optional adapter metadata sync hooks at `adapters/*/worktree/sync.py` (best-effort).
- Lets the owner adopt any manually created git worktree from any external agent/terminal into
  loome's tracking store (`worktree_bindings.json` + `stops` + optional `work_item` record) so it
  appears alongside autopilot runs in `status`, `branches overview`, and Workbench.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from core.workflow import stops as stops_store
from core.workflow.run_store import RunStore, default_db_path

LOOME_ROOT = Path(__file__).resolve().parents[2]
ADAPTERS_ENV = "LOOME_ADAPTERS_ROOT"
BINDINGS_FILE = "worktree_bindings.json"
CLOSED_RUN_STATUSES = frozenset({"done", "cancelled"})
PROTECTED_BRANCHES = frozenset({"main", "master", "develop", "dev", "head"})


class WorktreeBindError(Exception):
    def __init__(self, message: str, code: str = "invalid", **extra: Any):
        super().__init__(message)
        self.code = code
        self.extra = extra or {}


def _now_iso(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k.startswith("GIT_CONFIG")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    return env


def _git(cwd: Path | str, *args: str, timeout: int = 20) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", str(cwd), *args],
            capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
            env=_git_env(), timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _bindings_path(sr: Path | str) -> Path:
    return Path(sr) / "data" / BINDINGS_FILE


@contextmanager
def _lock(sr: Path | str):
    data_dir = Path(sr) / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / ".worktree_bindings.lock"
    fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _write_private(path: Path, data: dict) -> None:
    if path.parent.is_symlink():
        raise WorktreeBindError(f"refusing to write under symlink directory: {path.parent}", "security")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise WorktreeBindError(f"refusing to overwrite symlink target: {path}", "security")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=1) + "\n")
        if path.is_symlink():
            raise WorktreeBindError(f"refusing to overwrite symlink target: {path}", "security")
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def load_bindings(sr: Path | str) -> dict[str, dict[str, Any]]:
    """Read-only load of `{resolved_worktree_path: binding_dict}`."""
    path = _bindings_path(sr)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict) or raw.get("schema") != 1 or not isinstance(raw.get("bindings"), dict):
        return {}
    return {k: v for k, v in raw["bindings"].items() if isinstance(k, str) and isinstance(v, dict)}


def list_bindings(sr: Path | str) -> list[dict[str, Any]]:
    """Read-only list of all bound worktrees, newest first."""
    return sorted(load_bindings(sr).values(), key=lambda b: b.get("bound_at") or "", reverse=True)


def inspect_worktree(path: Path | str, *, parent_repo: Path | str | None = None) -> dict[str, Any]:
    """Inspect a git worktree or standalone clone; raises WorktreeBindError if not a git checkout.

    For linked worktrees, `parent_repo` is derived from `--git-common-dir`.
    For standalone clones, `parent_repo` must be passed explicitly by the caller;
    it is never set equal to `path` (avoiding self-referential bindings).
    """
    target = Path(path).expanduser()
    if not target.is_dir():
        raise WorktreeBindError(f"worktree path does not exist or is not a directory: {target}", "usage")
    top = _git(target, "rev-parse", "--show-toplevel")
    if top is None or top.returncode != 0 or not top.stdout.strip():
        raise WorktreeBindError(f"not a git worktree: {target}", "usage")
    wt_root = str(Path(top.stdout.strip()).resolve())
    git_marker = Path(wt_root) / ".git"
    workspace_kind = "linked_worktree" if git_marker.is_file() else "standalone_clone"
    if parent_repo is not None:
        resolved_parent = str(_resolve_repo_root(parent_repo))
        if resolved_parent == wt_root:
            raise WorktreeBindError(
                f"parent_repo cannot equal worktree path: {wt_root}",
                "usage",
            )
        repo_root: str | None = resolved_parent
        repo_name = Path(resolved_parent).name
    elif workspace_kind == "linked_worktree":
        common = _git(wt_root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if common is None or common.returncode != 0 or not common.stdout.strip():
            raise WorktreeBindError(f"cannot determine repository for worktree: {wt_root}", "invalid")
        common_dir = Path(common.stdout.strip()).resolve()
        candidate = str(common_dir.parent if common_dir.name == ".git" else common_dir)
        if candidate == wt_root:
            resolved_parent = None
            repo_root = None
            repo_name = Path(wt_root).name
        else:
            resolved_parent = candidate
            repo_root = candidate
            repo_name = Path(candidate).name
    else:
        resolved_parent = None
        repo_root = None
        repo_name = Path(wt_root).name
    br = _git(wt_root, "symbolic-ref", "--short", "-q", "HEAD")
    branch = br.stdout.strip() if br is not None and br.returncode == 0 and br.stdout.strip() else None
    hd = _git(wt_root, "rev-parse", "--verify", "-q", "HEAD")
    head = hd.stdout.strip() if hd is not None and hd.returncode == 0 and hd.stdout.strip() else None
    st = _git(wt_root, "status", "--porcelain", "--untracked-files=normal")
    dirty = bool(st is not None and st.returncode == 0 and st.stdout.strip())
    return {
        "path": wt_root,
        "repo": repo_root,
        "parent_repo": resolved_parent,
        "workspace_kind": workspace_kind,
        "repo_name": repo_name,
        "branch": branch,
        "head": head,
        "dirty": dirty,
    }


def _load_adapter_module(path: Path):
    spec = importlib.util.spec_from_file_location(f"loome_wt_sync_{abs(hash(str(path)))}", path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = prev
    return mod


def sync_worktree_metadata(binding: dict[str, Any], *, adapters_root: Path | None = None) -> list[dict[str, Any]]:
    """Best-effort metadata sync via dynamically discovered `adapters/*/worktree/sync.py` hooks."""
    root = Path(adapters_root) if adapters_root else Path(os.environ.get(ADAPTERS_ENV) or LOOME_ROOT / "adapters")
    if root.is_symlink() or not root.is_dir():
        return []
    try:
        root_res = root.resolve()
    except OSError:
        return []
    results: list[dict[str, Any]] = []
    for path in sorted(root.glob("*/worktree/sync.py")):
        worktree_dir = path.parent
        adapter_dir = worktree_dir.parent
        if adapter_dir.is_symlink() or worktree_dir.is_symlink() or path.is_symlink() or not path.is_file():
            continue
        try:
            resolved = path.resolve()
            if not (
                resolved.is_relative_to(root_res)
                and worktree_dir.resolve().is_relative_to(root_res)
                and adapter_dir.resolve().is_relative_to(root_res)
            ):
                continue
        except OSError:
            continue
        adapter = adapter_dir.name
        try:
            mod = _load_adapter_module(resolved)
            fn = getattr(mod, "sync", None) if mod is not None else None
            if not callable(fn):
                continue
            res = fn(dict(binding))
            ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
            entry: dict[str, Any] = {"adapter": adapter, "ok": ok, "result": res}
            if not ok and isinstance(res, dict) and res.get("error"):
                entry["error"] = res["error"]
            results.append(entry)
        except Exception as exc:  # noqa: BLE001 - best-effort adapter hook never blocks core workflow
            results.append({"adapter": adapter, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
    return results


def _build_binding(
    path: Path | str,
    *,
    work_item_ref: str | None = None,
    parent_repo: Path | str | None = None,
    run_id: str | None = None,
    session_id: str | None = None,
    host: str | None = None,
    title: str | None = None,
    source: str = "loome",
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    primary_ref = work_item_ref
    if not primary_ref:
        raise WorktreeBindError("work_item_ref is required", "usage")
    info = inspect_worktree(path, parent_repo=parent_repo)
    return {
        "path": info["path"],
        "repo": info["repo"],
        "parent_repo": info["parent_repo"],
        "workspace_kind": info["workspace_kind"],
        "repo_name": info["repo_name"],
        "branch": info["branch"],
        "head": info["head"],
        "work_item_ref": primary_ref,
        "run_id": run_id,
        "session_id": session_id,
        "host": host,
        "title": title or primary_ref,
        "source": source,
        "bound_at": _now_iso(now),
    }


def _finalize_binding(
    sr: Path,
    binding: dict[str, Any],
    *,
    bind_stops: bool = True,
    adapters_root: Path | None = None,
) -> dict[str, Any]:
    stops_bound = False
    if bind_stops:
        primary_ref = binding["work_item_ref"]
        resolved = binding["path"]
        session_id = binding.get("session_id")
        branch = binding.get("branch")
        try:
            stops_store.bind(sr, primary_ref, session=session_id, cwd=resolved, branch=branch)
            stops_bound = True
        except stops_store.StopsError:
            # If the session is already tracking an active task, still keep cwd binding when possible.
            if session_id:
                try:
                    stops_store.bind(sr, primary_ref, cwd=resolved, branch=branch)
                    stops_bound = True
                except stops_store.StopsError:
                    pass
    sync_results = sync_worktree_metadata(binding, adapters_root=adapters_root)
    return {"binding": binding, "stops_bound": stops_bound, "sync": sync_results}


def bind_worktree(
    state_root: Path | str,
    path: Path | str,
    *,
    work_item_ref: str | None = None,
    parent_repo: Path | str | None = None,
    run_id: str | None = None,
    session_id: str | None = None,
    host: str | None = None,
    title: str | None = None,
    source: str = "loome",
    bind_stops: bool = True,
    adapters_root: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Persist a worktree <-> work_item binding and run optional adapter sync."""
    sr = Path(state_root)
    binding = _build_binding(
        path,
        work_item_ref=work_item_ref,
        parent_repo=parent_repo,
        run_id=run_id,
        session_id=session_id,
        host=host,
        title=title,
        source=source,
        now=now,
    )
    with _lock(sr):
        bindings = load_bindings(sr)
        # Preserve an existing distinct parent_repo when re-binding a standalone clone without specifying one.
        if (
            parent_repo is None
            and binding.get("workspace_kind") == "standalone_clone"
            and binding.get("parent_repo") is None
        ):
            prior = bindings.get(binding["path"])
            if isinstance(prior, dict):
                prior_raw = prior.get("parent_repo") or prior.get("repo")
                if isinstance(prior_raw, str) and prior_raw.strip():
                    try:
                        prior_res = str(Path(prior_raw).expanduser().resolve())
                        if prior_res != binding["path"] and Path(prior_res).is_dir():
                            binding["parent_repo"] = prior_res
                            binding["repo"] = prior_res
                            binding["repo_name"] = Path(prior_res).name
                    except OSError:
                        pass
        bindings[binding["path"]] = binding
        _write_private(_bindings_path(sr), {"schema": 1, "bindings": bindings})
    return _finalize_binding(sr, binding, bind_stops=bind_stops, adapters_root=adapters_root)


def update_binding_metadata(
    state_root: Path | str,
    path: Path | str,
    *,
    parent_repo: Path | str | None = None,
    workspace_kind: str | None = None,
    clear_self_ref: bool = False,
) -> dict[str, Any]:
    """Safely repair `parent_repo`/`repo`/`workspace_kind` on an existing binding entry."""
    if path is None or not str(path).strip():
        raise WorktreeBindError("worktree path must be a non-empty string", "usage")
    sr = Path(state_root)
    raw_p = Path(path).expanduser()
    resolved = str(raw_p.resolve())
    with _lock(sr):
        bindings = load_bindings(sr)
        key = resolved if resolved in bindings else (str(raw_p) if str(raw_p) in bindings else None)
        if key is None:
            return {"updated": False, "path": resolved}
        rec = dict(bindings[key])
        changed = False
        if parent_repo is not None:
            pr = str(_resolve_repo_root(parent_repo))
            if pr == resolved:
                raise WorktreeBindError(f"parent_repo cannot equal worktree path: {resolved}", "usage")
            if rec.get("parent_repo") != pr or rec.get("repo") != pr or rec.get("repo_name") != Path(pr).name:
                rec["parent_repo"] = pr
                rec["repo"] = pr
                rec["repo_name"] = Path(pr).name
                changed = True
        elif clear_self_ref:
            for field in ("repo", "parent_repo"):
                val = rec.get(field)
                if isinstance(val, str) and val:
                    try:
                        if str(Path(val).expanduser().resolve()) == resolved:
                            rec[field] = None
                            changed = True
                    except OSError:
                        rec[field] = None
                        changed = True
        if workspace_kind and rec.get("workspace_kind") != workspace_kind:
            rec["workspace_kind"] = workspace_kind
            changed = True
        if changed:
            bindings[key] = rec
            _write_private(_bindings_path(sr), {"schema": 1, "bindings": bindings})
        return {"updated": changed, "path": resolved, "binding": rec}


def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")
    s = re.sub(r"\.{2,}", "-", s).strip("-.")
    return s or "worktree"


def _resolve_repo_root(repo: Path | str) -> Path:
    if repo is None or not str(repo).strip():
        raise WorktreeBindError("repository path must be a non-empty string", "usage")
    repo_p = Path(repo).expanduser()
    if not repo_p.is_dir():
        raise WorktreeBindError(f"repository does not exist or is not a directory: {repo_p}", "usage")
    common = _git(repo_p, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None or common.returncode != 0 or not common.stdout.strip():
        raise WorktreeBindError(f"not a git repository: {repo_p}", "usage")
    common_dir = Path(common.stdout.strip()).resolve()
    return common_dir.parent if common_dir.name == ".git" else common_dir


def _is_valid_worktree_dir(path: Path, expected_repo: Path) -> dict[str, Any] | None:
    if path.is_symlink() or not path.is_dir():
        return None
    git_marker = path / ".git"
    if git_marker.is_symlink() or not git_marker.exists():
        return None
    try:
        info = inspect_worktree(path)
    except WorktreeBindError:
        return None
    expected_res = str(expected_repo.resolve())
    if info["repo"] != expected_res or info["path"] == expected_res:
        return None
    return info


def _resolve_base_ref(repo_root: Path, explicit_base: str | None) -> str:
    if explicit_base is not None:
        b = explicit_base.strip()
        if not b or b.startswith("-"):
            raise WorktreeBindError(f"invalid base ref: {explicit_base!r}", "usage")
        chk = _git(repo_root, "rev-parse", "--verify", "-q", f"{b}^{{commit}}")
        if chk is None or chk.returncode != 0:
            raise WorktreeBindError(f"base ref not found in repository: {b}", "usage")
        return b
    sym = _git(repo_root, "symbolic-ref", "-q", "refs/remotes/origin/HEAD")
    if sym is not None and sym.returncode == 0 and sym.stdout.strip():
        target = sym.stdout.strip()
        chk = _git(repo_root, "rev-parse", "--verify", "-q", f"{target}^{{commit}}")
        if chk is not None and chk.returncode == 0:
            return target
    for cand in ("refs/remotes/origin/main", "refs/remotes/origin/master", "refs/heads/main", "refs/heads/master", "HEAD"):
        chk = _git(repo_root, "rev-parse", "--verify", "-q", f"{cand}^{{commit}}")
        if chk is not None and chk.returncode == 0:
            return cand
    raise WorktreeBindError(f"cannot resolve base commit in repository: {repo_root}", "usage")


def _validate_branch_name(repo_root: Path, branch: str) -> str:
    b = branch.strip()
    if not b or b.startswith("-") or b.lower() in PROTECTED_BRANCHES:
        raise WorktreeBindError(f"invalid or protected branch name: {branch!r}", "usage")
    chk = _git(repo_root, "check-ref-format", f"refs/heads/{b}")
    if chk is None or chk.returncode != 0:
        raise WorktreeBindError(f"invalid branch name: {branch!r}", "usage")
    return b


def _validate_worktrees_root(worktrees_root: Path | str | None, repo_root: Path) -> Path:
    if worktrees_root is not None:
        if not str(worktrees_root).strip():
            raise WorktreeBindError("worktrees_root cannot be empty", "usage")
        wt_root_raw = Path(worktrees_root).expanduser()
    else:
        wt_root_raw = repo_root.parent / f"{repo_root.name}-worktrees"
    if wt_root_raw.is_symlink():
        raise WorktreeBindError(f"refusing symlinked worktrees root: {wt_root_raw}", "security")
    if os.path.lexists(wt_root_raw) and not wt_root_raw.is_dir():
        raise WorktreeBindError(f"worktrees root is not a directory: {wt_root_raw}", "usage")
    wt_root = wt_root_raw.resolve()
    repo_res = repo_root.resolve()
    if wt_root == repo_res or wt_root.is_relative_to(repo_res):
        raise WorktreeBindError(f"worktrees root cannot be inside repository: {wt_root}", "usage")
    if os.path.lexists(wt_root / ".git"):
        raise WorktreeBindError(f"worktrees root cannot be a git repository: {wt_root}", "usage")
    return wt_root


def unbind_worktree(state_root: Path | str, path: Path | str) -> dict[str, Any]:
    """Remove a worktree binding entry from `worktree_bindings.json` and prune its stops cwd."""
    if path is None or not str(path).strip():
        raise WorktreeBindError("worktree path must be a non-empty string", "usage")
    sr = Path(state_root)
    raw_p = Path(path).expanduser()
    resolved = str(raw_p.resolve())
    unbound = False
    with _lock(sr):
        bindings = load_bindings(sr)
        if resolved in bindings:
            bindings.pop(resolved)
            unbound = True
        elif str(raw_p) in bindings:
            bindings.pop(str(raw_p))
            unbound = True
        if unbound:
            _write_private(_bindings_path(sr), {"schema": 1, "bindings": bindings})
    stops_unbound = stops_store.unbind_cwd(sr, resolved)
    return {"unbound": unbound, "stops_unbound": stops_unbound, "path": resolved}


def ensure_worktree(
    state_root: Path | str,
    repo: Path | str,
    *,
    work_item_ref: str,
    branch: str | None = None,
    base: str | None = None,
    worktrees_root: Path | str | None = None,
    session_id: str | None = None,
    host: str | None = None,
    title: str | None = None,
    adapters_root: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Ensure a single worktree exists and is bound for `(work_item_ref, repo)`, reusing if valid."""
    sr = Path(state_root)
    if not isinstance(work_item_ref, str) or not work_item_ref.strip():
        raise WorktreeBindError("work_item_ref must be a non-empty string", "usage")
    clean_ref = work_item_ref.strip()
    repo_root = _resolve_repo_root(repo)
    repo_root_str = str(repo_root)

    # Validate worktrees_root, branch, and base BEFORE creating any directories or files.
    slug = _slug(clean_ref)
    wt_root = _validate_worktrees_root(worktrees_root, repo_root)
    target_branch = _validate_branch_name(repo_root, branch if branch is not None else f"feat/{slug}")
    resolved_base = _resolve_base_ref(repo_root, base)

    reused = False
    used_base: str | None = None
    binding: dict[str, Any] | None = None

    with _lock(sr):
        bindings = load_bindings(sr)
        dead_keys: list[str] = []
        matched_valid: tuple[dict[str, Any], dict[str, Any]] | None = None

        for key, b in sorted(bindings.items(), key=lambda kv: kv[1].get("bound_at") or "", reverse=True):
            if (b.get("work_item_ref") or b.get("issue_ref")) != clean_ref:
                continue
            b_repo = b.get("parent_repo") or b.get("repo")
            if b_repo:
                try:
                    if str(Path(b_repo).expanduser().resolve()) != repo_root_str:
                        continue
                except OSError:
                    dead_keys.append(key)
                    continue
            cand = Path(b.get("path") or key)
            # Live standalone clones are owned by other flows; leave their bindings intact.
            if (
                cand.is_dir()
                and not cand.is_symlink()
                and (cand / ".git").is_dir()
                and not (cand / ".git").is_symlink()
            ):
                continue
            info = _is_valid_worktree_dir(cand, repo_root)
            if info is None:
                dead_keys.append(key)
                continue
            if matched_valid is None:
                matched_valid = (b, info)

        if matched_valid is not None:
            b, info = matched_valid
            if branch is not None and info.get("branch") != target_branch:
                raise WorktreeBindError(
                    f"existing worktree {info['path']} is on branch {info.get('branch')!r}, not {target_branch!r}",
                    "conflict",
                )
            for dk in dead_keys:
                bindings.pop(dk, None)
            binding = _build_binding(
                info["path"],
                work_item_ref=clean_ref,
                run_id=b.get("run_id"),
                session_id=session_id or b.get("session_id"),
                host=host or b.get("host"),
                title=title or b.get("title") or clean_ref,
                source=b.get("source") or "ensure",
                now=now,
            )
            bindings[binding["path"]] = binding
            _write_private(_bindings_path(sr), {"schema": 1, "bindings": bindings})
            reused = True
        else:
            # Prune stale git worktree records (e.g. manually deleted directory) before checking/adding.
            _git(repo_root, "worktree", "prune", timeout=20)
            for wt_info in _repo_worktrees(repo_root):
                if wt_info.get("branch") == target_branch and Path(wt_info["path"]).is_dir():
                    raise WorktreeBindError(
                        f"branch {target_branch!r} is already checked out at {wt_info['path']}",
                        "conflict",
                    )

            wt_root.mkdir(parents=True, exist_ok=True)
            mni = wt_root / ".metadata_never_index"
            if not os.path.lexists(mni):
                mni.write_text("", encoding="utf-8")

            wt_dir: Path | None = None
            for n in range(1, 21):
                cand_name = slug if n == 1 else f"{slug}-{n}"
                cand_dir = wt_root / cand_name
                if cand_dir.is_symlink():
                    raise WorktreeBindError(f"refusing symlinked worktree target: {cand_dir}", "security")
                if not os.path.lexists(cand_dir):
                    wt_dir = cand_dir
                    break
            if wt_dir is None:
                raise WorktreeBindError(f"cannot find unused worktree path under {wt_root} for {slug}", "conflict")

            existing_br = _git(repo_root, "rev-parse", "--verify", "-q", f"refs/heads/{target_branch}^{{commit}}")
            if existing_br is not None and existing_br.returncode == 0:
                add = _git(repo_root, "worktree", "add", str(wt_dir), target_branch, timeout=60)
                used_base = None
            else:
                add = _git(repo_root, "worktree", "add", "-b", target_branch, str(wt_dir), resolved_base, timeout=60)
                used_base = resolved_base
            if add is None or add.returncode != 0:
                err = (add.stderr if add else "git worktree add failed").strip()[:300]
                raise WorktreeBindError(f"git worktree add failed: {err}", "git")

            for dk in dead_keys:
                bindings.pop(dk, None)
            binding = _build_binding(
                wt_dir,
                work_item_ref=clean_ref,
                session_id=session_id,
                host=host,
                title=title or clean_ref,
                source="ensure",
                now=now,
            )
            bindings[binding["path"]] = binding
            _write_private(_bindings_path(sr), {"schema": 1, "bindings": bindings})

    final = _finalize_binding(sr, binding, bind_stops=True, adapters_root=adapters_root)
    out: dict[str, Any] = {
        "reused": reused,
        "path": final["binding"]["path"],
        "branch": final["binding"]["branch"],
        "binding": final["binding"],
        "stops_bound": final["stops_bound"],
        "sync": final["sync"],
    }
    if not reused:
        out["base"] = used_base
    return out


def _lookup_record(db: Any, ref: str) -> dict[str, Any] | None:
    if db is None or not ref:
        return None
    try:
        return db.get(ref)
    except Exception:  # noqa: BLE001
        return None


def adopt_worktree(
    state_root: Path | str,
    path: Path | str,
    *,
    work_item: str | None = None,
    title: str | None = None,
    session: str | None = None,
    host: str | None = None,
    db: Any = None,
    project: str | None = None,
    adapters_root: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Adopt a manually created external-agent worktree into loome's tracking store."""
    if not (work_item or title):
        raise WorktreeBindError("pass --work-item or --title to adopt a worktree", "usage")

    sr = Path(state_root)
    info = inspect_worktree(path)

    resolved_ref = work_item
    resolved_title = title
    work_item_created: dict[str, Any] | None = None

    if resolved_ref and db is not None:
        rec = _lookup_record(db, resolved_ref)
        if rec is not None and rec.get("kind") == "work_item":
            data = rec.get("data") or {}
            resolved_title = resolved_title or data.get("title")
            resolved_ref = rec.get("number") or rec.get("alias") or rec.get("id") or resolved_ref

    if not resolved_ref:
        # Create a work item when a data store is available; otherwise mint a local tracking ref.
        if db is not None:
            try:
                from types import SimpleNamespace
                import work_items as work_items_mod
                q = work_items_mod.WorkItems(db, project, None)
                created = q.add(SimpleNamespace(
                    title=resolved_title or info["branch"] or Path(info["path"]).name,
                    summary=f"Adopted external worktree at {info['path']} (branch: {info['branch'] or 'detached'})",
                    source="manual",
                    ref=f"worktree:{info['path']}",
                    kind="chore",
                    repo=[info["repo_name"]],
                    priority=None,
                    link=[],
                    requester=None,
                    assignee=None,
                    received_at=None,
                    due=None,
                    trigger=None,
                    by=host or "worktree-adopt",
                    bucket=None,
                    channel_origin=None,
                    callback=[],
                    input_id=None,
                    subject_version=None,
                    derived_from=[],
                    depends_on=[],
                ))
                work_item_created = created
                resolved_ref = created.get("number") or created.get("alias") or created.get("id")
            except Exception:  # noqa: BLE001 - fall back to local ref when store is uninitialized
                work_item_created = None
        if not resolved_ref:
            digest = hashlib.sha256(info["path"].encode("utf-8")).hexdigest()[:8]
            resolved_ref = f"WT-{digest}"

    result = bind_worktree(
        sr,
        info["path"],
        work_item_ref=resolved_ref,
        session_id=session,
        host=host,
        title=resolved_title or resolved_ref or info["branch"] or Path(info["path"]).name,
        source="adopt",
        bind_stops=True,
        adapters_root=adapters_root,
        now=now,
    )
    return {
        "adopted": True,
        "binding": result["binding"],
        "stops_bound": result["stops_bound"],
        "work_item_created": work_item_created,
        "sync": result["sync"],
    }


def _repo_worktrees(repo: Path) -> list[dict[str, Any]]:
    proc = _git(repo, "worktree", "list", "--porcelain", "-z")
    if proc is None or proc.returncode != 0:
        return []
    out: list[dict[str, Any]] = []
    for block in proc.stdout.split("\0\0"):
        fields = dict((f.split(" ", 1) + [""])[:2] for f in block.split("\0") if f)
        if "worktree" in fields:
            br = fields.get("branch", "")
            out.append({
                "path": str(Path(fields["worktree"]).resolve()),
                "head": fields.get("HEAD"),
                "main": not out,
                "bare": "bare" in fields,
                "branch": br[len("refs/heads/"):] if br.startswith("refs/heads/") else None,
            })
    return out


def _bound_paths_and_branches(sr: Path) -> tuple[set[str], set[str]]:
    bound_paths: set[str] = set()
    bound_branches: set[str] = set()
    for p, b in load_bindings(sr).items():
        bound_paths.add(str(Path(p).resolve()))
        if b.get("branch"):
            bound_branches.add(str(b["branch"]))
    db_path = default_db_path(sr)
    if db_path.is_file():
        try:
            for row in RunStore(db_path, read_only=True).list_runs(limit=100000):
                if row.get("status") in CLOSED_RUN_STATUSES:
                    continue
                if row.get("worktree"):
                    try:
                        bound_paths.add(str(Path(row["worktree"]).resolve()))
                    except OSError:
                        pass
                if row.get("branch"):
                    bound_branches.add(str(row["branch"]))
                ap_repos = ((row.get("start_args") or {}).get("autopilot") or {}).get("repos")
                if isinstance(ap_repos, list):
                    for entry in ap_repos:
                        if not isinstance(entry, dict):
                            continue
                        if entry.get("clone"):
                            try:
                                bound_paths.add(str(Path(entry["clone"]).resolve()))
                            except OSError:
                                pass
                        if entry.get("branch"):
                            bound_branches.add(str(entry["branch"]))
        except Exception:  # noqa: BLE001
            pass
    try:
        for issue in stops_store.load_issues(sr).values():
            if stops_store.is_done(issue) or (issue.get("work") or {}).get("closed"):
                continue
            for b in issue.get("sessions") or []:
                if b.get("cwd"):
                    try:
                        bound_paths.add(str(Path(b["cwd"]).resolve()))
                    except OSError:
                        pass
                if b.get("branch"):
                    bound_branches.add(str(b["branch"]))
    except Exception:  # noqa: BLE001
        pass
    return bound_paths, bound_branches


def _discover_repos_from_roots(roots: list[Path]) -> list[Path]:
    seen: dict[str, Path] = {}
    for base in roots:
        if not base.is_dir():
            continue
        candidates = [base] if (base / ".git").exists() else sorted(p for p in base.iterdir() if (p / ".git").exists())
        for cand in candidates:
            proc = _git(cand, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if proc is None or proc.returncode != 0 or not proc.stdout.strip():
                continue
            common = Path(proc.stdout.strip()).resolve()
            repo = common.parent if common.name == ".git" else common
            seen.setdefault(str(common), repo)
    return list(seen.values())


def list_unbound(
    state_root: Path | str,
    *,
    roots: list[str | Path] | None = None,
    include_main: bool = False,
) -> dict[str, Any]:
    """List git worktrees that are not bound to any loome issue, run, or stop-control record."""
    sr = Path(state_root)
    if roots:
        repos = _discover_repos_from_roots([Path(r).expanduser() for r in roots])
    else:
        import branch_sync
        repos = branch_sync.discover_repos(sr)

    bound_paths, bound_branches = _bound_paths_and_branches(sr)
    unbound: list[dict[str, Any]] = []
    total_worktrees = 0
    bound_count = 0

    for repo in repos:
        for wt in _repo_worktrees(repo):
            if wt["bare"]:
                continue
            if wt["main"] and not include_main:
                continue
            total_worktrees += 1
            is_bound = wt["path"] in bound_paths or (wt["branch"] is not None and wt["branch"] in bound_branches)
            if is_bound:
                bound_count += 1
                continue
            wt_p = Path(wt["path"])
            dirty = False
            if wt_p.is_dir():
                st = _git(wt_p, "status", "--porcelain", "--untracked-files=normal")
                dirty = bool(st is not None and st.returncode == 0 and st.stdout.strip())
            unbound.append({
                "path": wt["path"],
                "repo": str(repo),
                "repo_name": repo.name,
                "branch": wt["branch"],
                "head": wt["head"],
                "is_main": wt["main"],
                "dirty": dirty,
            })

    return {
        "unbound": unbound,
        "total_worktrees": total_worktrees,
        "bound_count": bound_count,
        "unbound_count": len(unbound),
    }
