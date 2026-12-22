"""Worktree <-> issue/intake binding and external manual task adoption.

Standard library only; zero hardcoded tool names.
- Stores canonical worktree bindings under `<state-root>/data/worktree_bindings.json` (0600, flocked).
- Dynamically invokes optional adapter metadata sync hooks at `adapters/*/worktree/sync.py` (best-effort).
- Lets the owner adopt any manually created git worktree from any external agent/terminal into
  loome's tracking store (`worktree_bindings.json` + `stops` + optional `intake` record) so it
  appears alongside autopilot runs in `status`, `branches overview`, and Workbench.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import importlib.util
import json
import os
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


def inspect_worktree(path: Path | str) -> dict[str, Any]:
    """Inspect a git worktree directory; raises WorktreeBindError if not a git worktree."""
    target = Path(path).expanduser()
    if not target.is_dir():
        raise WorktreeBindError(f"worktree path does not exist or is not a directory: {target}", "usage")
    top = _git(target, "rev-parse", "--show-toplevel")
    if top is None or top.returncode != 0 or not top.stdout.strip():
        raise WorktreeBindError(f"not a git worktree: {target}", "usage")
    wt_root = str(Path(top.stdout.strip()).resolve())
    common = _git(wt_root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None or common.returncode != 0 or not common.stdout.strip():
        raise WorktreeBindError(f"cannot determine repository for worktree: {wt_root}", "invalid")
    common_dir = Path(common.stdout.strip()).resolve()
    repo_root = str(common_dir.parent if common_dir.name == ".git" else common_dir)
    br = _git(wt_root, "symbolic-ref", "--short", "-q", "HEAD")
    branch = br.stdout.strip() if br is not None and br.returncode == 0 and br.stdout.strip() else None
    hd = _git(wt_root, "rev-parse", "--verify", "-q", "HEAD")
    head = hd.stdout.strip() if hd is not None and hd.returncode == 0 and hd.stdout.strip() else None
    st = _git(wt_root, "status", "--porcelain", "--untracked-files=normal")
    dirty = bool(st is not None and st.returncode == 0 and st.stdout.strip())
    return {
        "path": wt_root,
        "repo": repo_root,
        "repo_name": Path(repo_root).name,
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


def bind_worktree(
    state_root: Path | str,
    path: Path | str,
    *,
    issue_ref: str | None = None,
    intake_ref: str | None = None,
    iteration_ref: str | None = None,
    run_id: str | None = None,
    session_id: str | None = None,
    host: str | None = None,
    title: str | None = None,
    source: str = "loome",
    bind_stops: bool = True,
    adapters_root: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Persist a worktree <-> issue/intake/iteration binding and run optional adapter sync."""
    sr = Path(state_root)
    primary_ref = issue_ref or iteration_ref or intake_ref
    if not primary_ref:
        raise WorktreeBindError("at least one of issue_ref, intake_ref, or iteration_ref is required", "usage")

    info = inspect_worktree(path)
    resolved = info["path"]
    binding: dict[str, Any] = {
        "path": resolved,
        "repo": info["repo"],
        "repo_name": info["repo_name"],
        "branch": info["branch"],
        "head": info["head"],
        "issue_ref": primary_ref,
        "intake_ref": intake_ref,
        "iteration_ref": iteration_ref,
        "run_id": run_id,
        "session_id": session_id,
        "host": host,
        "title": title or primary_ref,
        "source": source,
        "bound_at": _now_iso(now),
    }

    with _lock(sr):
        bindings = load_bindings(sr)
        bindings[resolved] = binding
        _write_private(_bindings_path(sr), {"schema": 1, "bindings": bindings})

    stops_bound = False
    if bind_stops:
        try:
            stops_store.bind(sr, primary_ref, session=session_id, cwd=resolved, branch=info["branch"])
            stops_bound = True
        except stops_store.StopsError:
            # If the session is already tracking an active task, still keep cwd binding when possible.
            if session_id:
                try:
                    stops_store.bind(sr, primary_ref, cwd=resolved, branch=info["branch"])
                    stops_bound = True
                except stops_store.StopsError:
                    pass

    sync_results = sync_worktree_metadata(binding, adapters_root=adapters_root)
    return {"binding": binding, "stops_bound": stops_bound, "sync": sync_results}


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
    issue: str | None = None,
    intake_ref: str | None = None,
    iteration: str | None = None,
    title: str | None = None,
    session: str | None = None,
    host: str | None = None,
    db: Any = None,
    project: str | None = None,
    adapters_root: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Adopt a manually created external-agent worktree into loome's tracking store."""
    if not (issue or intake_ref or iteration or title):
        raise WorktreeBindError("pass --issue, --intake, --iteration, or --title to adopt a worktree", "usage")

    sr = Path(state_root)
    info = inspect_worktree(path)

    resolved_issue = issue
    resolved_intake = intake_ref
    resolved_iteration = iteration
    resolved_title = title
    intake_created: dict[str, Any] | None = None

    if resolved_issue and db is not None:
        rec = _lookup_record(db, resolved_issue)
        if rec is not None:
            data = rec.get("data") or {}
            resolved_title = resolved_title or data.get("title")
            if rec.get("kind") == "iteration":
                resolved_iteration = resolved_iteration or rec.get("number") or rec.get("alias") or rec.get("id")
            elif rec.get("kind") == "intake":
                resolved_intake = resolved_intake or rec.get("id")
                for wi in data.get("work_items") or []:
                    key = wi.get("id") or wi.get("ref") if isinstance(wi, dict) else wi
                    if key:
                        resolved_iteration = resolved_iteration or str(key)
                        break

    if resolved_intake and db is not None:
        rec = _lookup_record(db, resolved_intake)
        if rec is not None:
            data = rec.get("data") or {}
            resolved_intake = rec.get("id") or resolved_intake
            resolved_issue = resolved_issue or rec.get("number") or rec.get("alias") or rec.get("id")
            resolved_title = resolved_title or data.get("title")
            for wi in data.get("work_items") or []:
                key = wi.get("id") or wi.get("ref") if isinstance(wi, dict) else wi
                if key:
                    resolved_iteration = resolved_iteration or str(key)
                    break

    if not (resolved_issue or resolved_intake or resolved_iteration):
        # Create an intake item when a data store is available; otherwise mint a local tracking ref.
        if db is not None:
            try:
                from types import SimpleNamespace
                import intake as intake_mod
                q = intake_mod.Intake(db, project, None)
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
                intake_created = created
                resolved_intake = created.get("id")
                resolved_issue = created.get("number") or created.get("alias") or created.get("id")
            except Exception:  # noqa: BLE001 - fall back to local ref when store is uninitialized
                intake_created = None
        if not resolved_issue:
            digest = hashlib.sha256(info["path"].encode("utf-8")).hexdigest()[:8]
            resolved_issue = f"WT-{digest}"

    result = bind_worktree(
        sr,
        info["path"],
        issue_ref=resolved_issue or resolved_iteration or resolved_intake,
        intake_ref=resolved_intake,
        iteration_ref=resolved_iteration,
        session_id=session,
        host=host,
        title=resolved_title or resolved_issue or info["branch"] or Path(info["path"]).name,
        source="adopt",
        bind_stops=True,
        adapters_root=adapters_root,
        now=now,
    )
    return {
        "adopted": True,
        "binding": result["binding"],
        "stops_bound": result["stops_bound"],
        "intake_created": intake_created,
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
