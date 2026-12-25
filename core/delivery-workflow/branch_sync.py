"""Safe automatic default-branch fast-forward sync (IN-6738c657).

Standard library only; zero hardcoded tool names.
Scans registered repositories (from `<state-root>/repos.json` or `<state-root>/local/repos.json`,
or explicit `--repo` paths), fetches `origin` with a bounded timeout, and fast-forwards the local
default branch ONLY when strictly safe (`behind > 0`, `ahead == 0`, and working tree clean when
checked out). Dirty or diverged checkouts are NEVER modified; their status and behind count are
recorded for Workbench and `delivery.py status` / `branches overview`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

_STORE_DIR = Path(__file__).resolve().parent.parent / "store"
if str(_STORE_DIR) not in sys.path:
    sys.path.append(str(_STORE_DIR))
import model as store_model  # noqa: E402

DEFAULT_FETCH_TIMEOUT_S = 30
DEFAULT_INTERVAL_S = 1800
STATUS_REL = ("branches", "sync-status.json")


class BranchSyncError(Exception):
    def __init__(self, message: str, code: str = "state", **extra: Any):
        super().__init__(message)
        self.code = code
        self.extra = extra or {}


def _utcnow(now: dt.datetime | None = None) -> dt.datetime:
    return (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k.startswith("GIT_CONFIG")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    return env


def _git(cwd: Path | str, *args: str, timeout: int = DEFAULT_FETCH_TIMEOUT_S) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", str(cwd), *args],
            capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
            env=_git_env(), timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(["git", *args], 124, "", f"timed out after {timeout}s")
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(["git", *args], 1, "", f"{type(exc).__name__}: {exc}")


def _write_private(path: Path, data: dict) -> None:
    if path.parent.is_symlink():
        raise OSError(f"refusing to write under symlink directory: {path.parent}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise OSError(f"refusing to overwrite symlink target: {path}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=1) + "\n")
        if path.is_symlink():
            raise OSError(f"refusing to overwrite symlink target: {path}")
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def status_path(sr: Path | str) -> Path:
    return Path(sr).joinpath(*STATUS_REL)


def read_status(sr: Path | str) -> dict[str, Any] | None:
    """Read-only load of the last recorded branch sync summary, or None."""
    path = status_path(sr)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _extract_paths(data: Any) -> list[str]:
    paths: list[str] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, str) and item:
                paths.append(item)
            elif isinstance(item, dict) and isinstance(item.get("path"), str):
                paths.append(item["path"])
        return paths
    if not isinstance(data, dict):
        return paths
    if isinstance(data.get("repos"), list):
        paths.extend(_extract_paths(data["repos"]))
    elif isinstance(data.get("repos"), dict):
        paths.extend(v for v in data["repos"].values() if isinstance(v, str) and v)
    projects = data.get("projects")
    if isinstance(projects, dict):
        for proj_path, entry in projects.items():
            if isinstance(proj_path, str) and proj_path:
                paths.append(proj_path)
            if isinstance(entry, list):
                paths.extend(_extract_paths(entry))
            elif isinstance(entry, dict):
                paths.extend(_extract_paths(entry.get("repos")))
    return paths


def discover_repos(state_root: Path | str, explicit: list[str | Path] | None = None) -> list[Path]:
    """Return deduplicated main checkout paths for explicit repos or registered repos.json entries."""
    raw_paths: list[Path] = []
    if explicit:
        raw_paths = [Path(p).expanduser() for p in explicit]
    else:
        sr = Path(state_root)
        for rel in (sr / "repos.json", sr / "local" / "repos.json"):
            if not rel.is_file():
                continue
            try:
                data = json.loads(rel.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for p in _extract_paths(data):
                raw_paths.append(Path(p).expanduser())

    seen: dict[str, Path] = {}
    for cand in raw_paths:
        if not cand.is_dir():
            continue
        common_p = _git(cand, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=10)
        if common_p is None or common_p.returncode != 0 or not common_p.stdout.strip():
            continue
        common = Path(common_p.stdout.strip()).resolve()
        main_checkout = common.parent if common.name == ".git" else common
        if main_checkout.is_dir():
            seen.setdefault(str(common), main_checkout)
    return list(seen.values())


def _is_dirty(wt: Path) -> bool:
    st = _git(wt, "status", "--porcelain", "--untracked-files=normal", timeout=15)
    if st is None or st.returncode != 0 or st.stdout.strip():
        return True
    gd = _git(wt, "rev-parse", "--absolute-git-dir", timeout=10)
    if gd is None or gd.returncode != 0 or not gd.stdout.strip():
        return True
    own = Path(gd.stdout.strip())
    for marker in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG"):
        if (own / marker).exists():
            return True
    return False


def _default_branch(repo: Path) -> str | None:
    sym = _git(repo, "symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD", timeout=10)
    if sym is not None and sym.returncode == 0 and sym.stdout.strip().startswith("origin/"):
        name = sym.stdout.strip()[len("origin/"):]
        chk = _git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{name}^{{commit}}", timeout=10)
        if chk is not None and chk.returncode == 0:
            return name
    for cand in ("main", "master"):
        chk = _git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{cand}^{{commit}}", timeout=10)
        if chk is not None and chk.returncode == 0:
            return cand
    return None


def _checked_out_worktree(repo: Path, branch: str) -> Path | None:
    proc = _git(repo, "worktree", "list", "--porcelain", "-z", timeout=10)
    if proc is None or proc.returncode != 0:
        return None
    target_ref = f"refs/heads/{branch}"
    for block in proc.stdout.split("\0\0"):
        fields = dict((f.split(" ", 1) + [""])[:2] for f in block.split("\0") if f)
        if fields.get("branch") == target_ref and "worktree" in fields:
            return Path(fields["worktree"]).resolve()
    return None


def sync_repo(
    repo: Path | str,
    *,
    check_only: bool = False,
    fetch_timeout: int = DEFAULT_FETCH_TIMEOUT_S,
    delivery_cfg: dict | None = None,
) -> dict[str, Any]:
    """Safely check and optionally fast-forward one repository's local default branch."""
    repo_path = Path(repo).expanduser().resolve()
    entry: dict[str, Any] = {
        "repo": repo_path.name,
        "path": str(repo_path),
        "default_branch": None,
        "current_branch": None,
        "status": "error",
        "updated": False,
        "behind": 0,
        "ahead": 0,
    }
    if not repo_path.is_dir():
        entry["status"] = "missing"
        return entry

    remote = _git(repo_path, "remote", "get-url", "origin", timeout=10)
    if remote is None or remote.returncode != 0:
        entry["status"] = "no_remote"
        return entry

    cur = _git(repo_path, "symbolic-ref", "--short", "-q", "HEAD", timeout=10)
    current_branch = cur.stdout.strip() if cur is not None and cur.returncode == 0 and cur.stdout.strip() else None
    entry["current_branch"] = current_branch

    fetched = _git(repo_path, "fetch", "--prune", "--quiet", "origin", timeout=fetch_timeout)
    if fetched is None or fetched.returncode != 0:
        entry["status"] = "fetch_failed"
        entry["error"] = ((fetched.stderr if fetched else "") or "git fetch failed").strip()[:200]
        return entry

    default = _default_branch(repo_path)
    if not default:
        entry["status"] = "no_default_branch"
        return entry
    entry["default_branch"] = default
    if delivery_cfg is not None and store_model.is_branch_protected(repo_path.name, default, delivery_cfg):
        entry["status"] = "protected"
        return entry

    local_ref = f"refs/heads/{default}"
    remote_ref = f"refs/remotes/origin/{default}"
    local_sha_p = _git(repo_path, "rev-parse", "--verify", "-q", f"{local_ref}^{{commit}}", timeout=10)
    remote_sha_p = _git(repo_path, "rev-parse", "--verify", "-q", f"{remote_ref}^{{commit}}", timeout=10)
    if local_sha_p is None or local_sha_p.returncode != 0:
        entry["status"] = "no_local_default"
        return entry
    if remote_sha_p is None or remote_sha_p.returncode != 0:
        entry["status"] = "no_default_branch"
        return entry

    local_sha = local_sha_p.stdout.strip()
    remote_sha = remote_sha_p.stdout.strip()
    lr = _git(repo_path, "rev-list", "--left-right", "--count", f"{local_ref}...{remote_ref}", timeout=15)
    if lr is None or lr.returncode != 0:
        entry["status"] = "error"
        entry["error"] = ((lr.stderr if lr else "") or "rev-list failed").strip()[:200]
        return entry
    parts = lr.stdout.strip().split()
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        entry["status"] = "error"
        return entry
    ahead, behind = int(parts[0]), int(parts[1])
    entry["ahead"] = ahead
    entry["behind"] = behind

    if ahead == 0 and behind == 0:
        entry["status"] = "up_to_date"
        return entry
    if ahead > 0:
        entry["status"] = "diverged"
        return entry

    def _synced_summary(method: str) -> dict[str, Any]:
        new_p = _git(repo_path, "rev-parse", "--verify", "-q", f"{local_ref}^{{commit}}", timeout=10)
        to_sha = (
            new_p.stdout.strip()
            if new_p is not None and new_p.returncode == 0 and new_p.stdout.strip()
            else remote_sha
        )
        cnt_p = _git(repo_path, "rev-list", "--count", f"{local_sha}..{to_sha}", timeout=10)
        synced = (
            int(cnt_p.stdout.strip())
            if cnt_p is not None and cnt_p.returncode == 0 and cnt_p.stdout.strip().isdigit()
            else behind
        )
        entry.update(status="synced", updated=True, method=method,
                     from_sha=local_sha, to_sha=to_sha, commits_synced=synced, behind=0)
        return entry

    # Strictly behind > 0 and ahead == 0 (fast-forwardable).
    checked_wt = _checked_out_worktree(repo_path, default)
    if checked_wt is not None:
        if _is_dirty(checked_wt):
            entry["status"] = "dirty"
            return entry
        if check_only:
            entry["status"] = "behind"
            return entry
        merged = _git(checked_wt, "merge", "--ff-only", "--quiet", remote_ref, timeout=30)
        if merged is None or merged.returncode != 0:
            entry["status"] = "ff_failed"
            entry["error"] = ((merged.stderr if merged else "") or "merge --ff-only failed").strip()[:200]
            return entry
        return _synced_summary("merge_ff_only")

    # Default branch is NOT checked out anywhere: update ref directly without touching working tree.
    if check_only:
        entry["status"] = "behind"
        return entry
    upd = _git(repo_path, "fetch", "--quiet", "origin", f"refs/heads/{default}:refs/heads/{default}",
               timeout=fetch_timeout)
    if upd is None or upd.returncode != 0:
        entry["status"] = "ff_failed"
        entry["error"] = ((upd.stderr if upd else "") or "fetch refspec ff-only failed").strip()[:200]
        return entry
    return _synced_summary("fetch_refspec")


def sync_all(
    state_root: Path | str | None = None,
    *,
    repos: list[str | Path] | None = None,
    check_only: bool = False,
    fetch_timeout: int = DEFAULT_FETCH_TIMEOUT_S,
    now: dt.datetime | None = None,
    delivery_cfg: dict | None = None,
) -> dict[str, Any]:
    """Run safe default-branch sync across all discovered or explicit repositories."""
    ts = _utcnow(now)
    targets = discover_repos(state_root, repos) if (state_root is not None or repos) else []
    results = [
        sync_repo(r, check_only=check_only, fetch_timeout=fetch_timeout, delivery_cfg=delivery_cfg)
        for r in targets
    ]
    counts: dict[str, int] = {}
    for r in results:
        st = r["status"]
        counts[st] = counts.get(st, 0) + 1
    out: dict[str, Any] = {
        "at": _iso(ts),
        "check_only": bool(check_only),
        "total": len(results),
        "counts": counts,
        "repos": results,
    }
    if state_root is not None and not check_only:
        try:
            _write_private(status_path(state_root), out)
        except OSError:
            pass
    return out
