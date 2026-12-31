"""Worktree lifecycle reclamation and periodic worktree garbage collection (D-4ce2ebca).

Standard library only; zero hardcoded tool names.
- Dynamically discovers adapter worktree roots at `adapters/*/worktree/roots.py`.
- Pass 1: Reclaims bound worktrees (`worktree_bindings.json`) whose work item is
  settled or whose branch is merged into trunk (unforced remove when clean & merged; verified
  private-ref backup before trashing when dirty or unmerged on a settled work item).
- Pass 2: Across discovered/configured roots, trashes broken `.git` pointers, empty directories,
  and top-level build artifacts (`node_modules`, `dist`) in worktrees idle > `artifact_strip_days`.
- Pass 3: Across discovered/configured roots, reclaims worktrees idle > `stale_days` (clean &
  merged removed directly; dirty or unmerged saved to a verified private ref before trashing).
- Pass 4: Bounded cleanup of orphaned stale `$TMPDIR/loome-*` temp directories older than
  `tmp_stale_hours` (default 24h), refusing symlinks and active paths.
- Active runs (`runs.db`), active non-done `stops` issues, symlinks, and main checkouts are
  strictly protected and never modified.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

import branch_sync
import ready_reconcile
import worktree_bind
from core.workflow import autopilot_config, stops as stops_store
from core.workflow.run_store import RunStore, default_db_path

LOOME_ROOT = Path(__file__).resolve().parents[2]
_STORE_DIR = LOOME_ROOT / "core" / "store"
if str(_STORE_DIR) not in sys.path:
    sys.path.append(str(_STORE_DIR))
import model as store_model  # noqa: E402
ADAPTERS_ENV = worktree_bind.ADAPTERS_ENV

DEFAULT_INTERVAL_S = 21600  # 6 hours
DEFAULT_ARTIFACT_STRIP_DAYS = 7
DEFAULT_STALE_DAYS = 21
DEFAULT_BUDGET_S = 30.0
DEFAULT_MAX_ACTIONS = 10
WATCHMAN_TIMEOUT_S = 5
DEFAULT_TMP_STALE_HOURS = 24.0
STALE_TMP_PREFIXES = (
    "loome-full-suite-",
    "loome-self-apply-",
    "loome-test-",
)
ARTIFACT_DIR_NAMES = frozenset({"node_modules", "dist"})
SAVED_WORKTREE_PREFIX = "refs/loome/saved/worktree/"
SETTLED_WORK_STATUSES = frozenset({"cancelled", "declined", "duplicate", "done", "released", "archived"})
PROTECTED_BRANCHES = frozenset({"main", "master", "develop", "dev", "head"})
CLOSED_RUN_STATUSES = frozenset({"done", "cancelled", "failed"})

MAX_WALK_ENTRIES = 2000
MAX_WALK_DEPTH = 6


class WorktreeGcError(Exception):
    def __init__(self, message: str, code: str = "state", **extra: Any):
        super().__init__(message)
        self.code = code
        self.extra = extra or {}


def _utcnow(now: dt.datetime | None = None) -> dt.datetime:
    return (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")
    s = re.sub(r"\.{2,}", "-", s).strip("-.")
    return s or "worktree"


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k.startswith("GIT_CONFIG")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    return env


_CMD_WRAPPER: contextvars.ContextVar[Callable[[list[str]], list[str]] | None] = contextvars.ContextVar(
    "worktree_gc_cmd_wrapper", default=None
)


def _wrap_cmd(cmd: list[str]) -> list[str]:
    wrapper = _CMD_WRAPPER.get()
    if callable(wrapper):
        try:
            wrapped = list(wrapper(list(cmd)))
            return wrapped if wrapped else list(cmd)
        except Exception:  # noqa: BLE001 - graceful fallback to unwrapped argv
            return list(cmd)
    return list(cmd)


def _git(cwd: Path | str, *args: str, timeout: int = 30) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            _wrap_cmd([
                "git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                "-c", "protocol.ext.allow=never", "-C", str(cwd), *args,
            ]),
            capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
            env=_git_env(), timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _watchman_watch_del(path: Path) -> bool:
    """Best-effort `watchman watch-del <path>` before removing a worktree (fail-soft, short timeout)."""
    if path.is_symlink():
        return False
    watchman_bin = shutil.which("watchman")
    if not watchman_bin:
        return False
    try:
        proc = subprocess.run(
            _wrap_cmd([watchman_bin, "watch-del", str(path)]),
            capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
            timeout=WATCHMAN_TIMEOUT_S,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _trash_path(path: Path, trasher: Callable[[Path], Any] | None = None) -> tuple[bool, str | None]:
    """Safely move `path` to Trash (or via injected `trasher`). Never falls back to rmtree."""
    if path.is_symlink():
        return False, "symlink"
    if not os.path.lexists(path):
        return True, None
    if trasher is not None:
        try:
            trasher(path)
        except Exception as exc:  # noqa: BLE001
            return False, f"trash_failed:{type(exc).__name__}"
        if os.path.lexists(path):
            return False, "trash_failed"
        return True, None
    trash_bin = shutil.which("trash")
    if not trash_bin:
        return False, "trash_unavailable"
    try:
        proc = subprocess.run(
            _wrap_cmd([trash_bin, str(path)]),
            capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"trash_failed:{type(exc).__name__}"
    if proc.returncode != 0 or os.path.lexists(path):
        return False, "trash_failed"
    return True, None


def _load_adapter_roots_module(path: Path):
    spec = importlib.util.spec_from_file_location(f"loome_wt_roots_{abs(hash(str(path)))}", path)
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


def discover_adapter_roots(
    *,
    adapters_root: Path | None = None,
    home: Path | None = None,
) -> list[Path]:
    """Discover candidate worktree roots via `adapters/*/worktree/roots.py` with symlink containment."""
    root = Path(adapters_root) if adapters_root else Path(os.environ.get(ADAPTERS_ENV) or LOOME_ROOT / "adapters")
    if root.is_symlink() or not root.is_dir():
        return []
    try:
        root_res = root.resolve()
    except OSError:
        return []
    found: list[Path] = []
    for path in sorted(root.glob("*/worktree/roots.py")):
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
        try:
            mod = _load_adapter_roots_module(resolved)
            fn = getattr(mod, "roots", None) if mod is not None else None
            if not callable(fn):
                continue
            cand_list = fn(home=home)
            if isinstance(cand_list, (list, tuple)):
                for item in cand_list:
                    if isinstance(item, (str, Path)) and str(item).strip():
                        found.append(Path(item).expanduser())
        except Exception:  # noqa: BLE001 - best-effort adapter discovery
            continue
    return found


def _load_cfg(sr: Path, config: dict[str, Any] | None) -> dict[str, Any]:
    if config is not None:
        return config
    try:
        return autopilot_config.load(sr)
    except autopilot_config.AutopilotConfigError as exc:
        raise WorktreeGcError(str(exc), "config") from exc


def _load_bindings_strict(sr: Path) -> dict[str, dict[str, Any]]:
    """Validate `<state-root>/data/worktree_bindings.json` fail-closed before loading."""
    bpath = worktree_bind._bindings_path(sr)
    if bpath.is_symlink() or bpath.parent.is_symlink():
        raise WorktreeGcError(f"worktree bindings path is a symlink: {bpath}", "state")
    if not os.path.lexists(bpath):
        return {}
    if not bpath.is_file():
        raise WorktreeGcError(f"worktree bindings path is not a regular file: {bpath}", "state")
    try:
        raw = json.loads(bpath.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorktreeGcError(f"cannot read worktree bindings {bpath}: {type(exc).__name__}: {exc}", "state") from exc
    if (
        not isinstance(raw, dict)
        or raw.get("schema") != 1
        or not isinstance(raw.get("bindings"), dict)
        or any(not isinstance(k, str) or not isinstance(v, dict) for k, v in raw["bindings"].items())
    ):
        raise WorktreeGcError(f"invalid worktree bindings schema in {bpath}", "state")
    return {k: v for k, v in raw["bindings"].items() if isinstance(k, str) and isinstance(v, dict)}


def _is_autopilot_clone_dir(sr: Path | None, path: Path) -> bool:
    if sr is None:
        return False
    try:
        ap_root = (Path(sr) / "autopilot" / "worktrees").resolve()
        p_res = path.resolve()
    except OSError:
        return False
    return p_res != ap_root and ap_root in p_res.parents


def _valid_parent_repo_path(
    sr: Path | None,
    binding_path: Path | None,
    raw_repo: Any,
    *,
    check_git: bool = False,
) -> Path | None:
    """Return resolved host repo path iff it is distinct from `binding_path` and not an autopilot clone."""
    if not isinstance(raw_repo, str) or not raw_repo.strip():
        return None
    cand = Path(raw_repo).expanduser()
    if cand.is_symlink() or not cand.is_dir():
        return None
    try:
        cand_res = cand.resolve()
    except OSError:
        return None
    if binding_path is not None:
        try:
            if cand_res == binding_path.resolve():
                return None
        except OSError:
            return None
    if sr is not None:
        try:
            ap_root = (Path(sr) / "autopilot" / "worktrees").resolve()
            if cand_res == ap_root or ap_root in cand_res.parents:
                return None
        except OSError:
            pass
    if check_git:
        chk = _git(cand_res, "rev-parse", "--git-dir", timeout=10)
        if chk is None or chk.returncode != 0:
            return None
    return cand_res


def _is_binding_self_ref(binding: dict[str, Any], wt_res: str) -> bool:
    for field in ("repo", "parent_repo"):
        val = binding.get(field)
        if isinstance(val, str) and val.strip():
            try:
                if str(Path(val).expanduser().resolve()) == wt_res:
                    return True
            except OSError:
                continue
    return False


def _collect_run_parent_repos(sr: Path) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Read-only lookup returning `(by_clone, by_run_id)` parent-repo mappings from `runs.db`."""
    by_clone: dict[str, str] = {}
    by_run_id: dict[str, dict[str, str]] = {}
    db_path = default_db_path(sr)
    if db_path.is_symlink() or not os.path.lexists(db_path):
        return by_clone, by_run_id
    try:
        rows = RunStore(db_path, read_only=True).list_runs(limit=100000)
    except Exception:  # noqa: BLE001
        return by_clone, by_run_id
    for row in rows:
        run_id = row.get("run_id")
        ap = ((row.get("start_args") or {}).get("autopilot") or {})
        pairs: list[tuple[Any, Any]] = []
        if ap.get("clone") and ap.get("repo"):
            pairs.append((ap.get("clone"), ap.get("repo")))
        elif row.get("worktree") and ap.get("repo") and not ap.get("repos"):
            pairs.append((row.get("worktree"), ap.get("repo")))
        ap_repos = ap.get("repos")
        if isinstance(ap_repos, list):
            for entry in ap_repos:
                if isinstance(entry, dict) and entry.get("clone") and entry.get("repo"):
                    pairs.append((entry.get("clone"), entry.get("repo")))
        for clone_raw, repo_raw in pairs:
            if not isinstance(clone_raw, str) or not clone_raw.strip():
                continue
            try:
                clone_p = Path(clone_raw).expanduser()
                clone_res = str(clone_p.resolve())
            except OSError:
                continue
            parent_p = _valid_parent_repo_path(sr, clone_p, repo_raw)
            if parent_p is None:
                continue
            parent_res = str(parent_p)
            by_clone.setdefault(clone_res, parent_res)
            if isinstance(run_id, str) and run_id:
                by_run_id.setdefault(run_id, {})[clone_res] = parent_res
    return by_clone, by_run_id


def _resolve_repo_with_runs(
    entry_path: Path,
    entry_res: str,
    binding: dict[str, Any],
    bindings: dict[str, dict[str, Any]],
    registered_repos: list[Path],
    run_parent_by_clone: dict[str, str],
    run_parent_by_id: dict[str, dict[str, str]],
    *,
    sr: Path | None = None,
    reg_origins: dict[str, str | None] | None = None,
) -> tuple[Path | None, bool, str | None]:
    """Resolve `(parent_repo, is_linked, branch)`, falling back to `runs.db` for standalone clones."""
    repo_path, is_linked, branch = _resolve_repo_for_entry(
        entry_path, bindings, registered_repos, sr=sr, reg_origins=reg_origins
    )
    if repo_path is None and not is_linked:
        git_marker = entry_path / ".git"
        if not git_marker.is_symlink() and git_marker.is_dir():
            run_id = binding.get("run_id")
            cand_raw = (
                (run_parent_by_id.get(run_id) or {}).get(entry_res)
                if isinstance(run_id, str) and run_id
                else None
            ) or run_parent_by_clone.get(entry_res)
            repo_path = _valid_parent_repo_path(sr, entry_path, cand_raw, check_git=True)
    return repo_path, is_linked, branch


def discover_roots(
    state_root: Path | str,
    *,
    roots: list[str | Path] | None = None,
    config: dict[str, Any] | None = None,
    adapters_root: Path | None = None,
    home: Path | None = None,
    bindings: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[Path], set[str], list[Path]]:
    """Return `(discovered_roots, main_repo_roots, registered_repos)`."""
    sr = Path(state_root)
    cfg = _load_cfg(sr, config)
    registered_repos = branch_sync.discover_repos(sr)
    all_bindings = bindings if bindings is not None else worktree_bind.load_bindings(sr)

    known_repos: list[Path] = list(registered_repos)
    for key, b in all_bindings.items():
        wt_raw = b.get("path") or key
        wt_p = Path(wt_raw).expanduser() if isinstance(wt_raw, str) and wt_raw else None
        raw_parent = b.get("parent_repo") or b.get("repo")
        valid_parent = _valid_parent_repo_path(sr, wt_p, raw_parent)
        if valid_parent is not None:
            known_repos.append(valid_parent)

    main_repo_roots: set[str] = set()
    for r in known_repos:
        try:
            rr = r.resolve()
            if _is_autopilot_clone_dir(sr, rr):
                continue
            main_repo_roots.add(str(rr))
        except OSError:
            pass

    candidates: list[Path] = []
    if roots:
        candidates.extend(Path(r).expanduser() for r in roots)
    wgc_cfg = cfg.get("worktree_gc") if isinstance(cfg.get("worktree_gc"), dict) else {}
    cfg_roots = wgc_cfg.get("roots")
    if isinstance(cfg_roots, list):
        for r in cfg_roots:
            if isinstance(r, str) and r.strip():
                candidates.append(Path(r).expanduser())
    candidates.extend(discover_adapter_roots(adapters_root=adapters_root, home=home))
    for r in known_repos:
        try:
            rr = r.resolve()
            candidates.append(rr.parent / f"{rr.name}-worktrees")
        except OSError:
            pass

    deduped: list[Path] = []
    seen: set[str] = set()
    for cand in candidates:
        try:
            if cand.is_symlink() or not cand.is_dir():
                continue
            res = cand.resolve()
            res_str = str(res)
            if res_str in main_repo_roots or os.path.lexists(res / ".git"):
                continue
            if res_str not in seen:
                seen.add(res_str)
                deduped.append(res)
        except OSError:
            continue
    return deduped, main_repo_roots, registered_repos


def _session_has_id(sess: dict[str, Any]) -> bool:
    if any(isinstance(sid, str) and sid.strip() for sid in (sess.get("ids") or [])):
        return True
    for key in ("session", "desktop_session"):
        val = sess.get(key)
        if isinstance(val, str) and val.strip():
            return True
    return False


def _is_draft_cwd_placeholder(issue: dict[str, Any]) -> bool:
    """True when a stops issue is only an untracked draft cwd placeholder (no criteria, work, or session id)."""
    if issue.get("status") != "draft" or issue.get("criteria") or issue.get("work") is not None or issue.get("paused"):
        return False
    sessions = issue.get("sessions") or []
    return not any(_session_has_id(s) for s in sessions if isinstance(s, dict))


def _collect_active_state(sr: Path) -> dict[str, set[str]]:
    """Collect active run and stops protection sets fail-closed on unreadable stores."""
    run_paths: set[str] = set()
    run_branches: set[str] = set()
    tracked_stops_paths: set[str] = set()
    tracked_stops_branches: set[str] = set()
    tracked_stops_refs: set[str] = set()
    draft_stops_paths: set[str] = set()
    draft_stops_branches: set[str] = set()
    draft_stops_refs: set[str] = set()

    db_path = default_db_path(sr)
    if db_path.is_symlink():
        raise WorktreeGcError(f"runs db is a symlink: {db_path}", "state")
    if os.path.lexists(db_path):
        try:
            rows = RunStore(db_path, read_only=True).list_runs(limit=100000)
        except Exception as exc:  # noqa: BLE001
            raise WorktreeGcError(f"cannot read runs db {db_path}: {type(exc).__name__}: {exc}", "state") from exc
        for row in rows:
            if row.get("status") in CLOSED_RUN_STATUSES:
                continue
            if row.get("worktree"):
                try:
                    run_paths.add(str(Path(row["worktree"]).expanduser().resolve()))
                except OSError:
                    pass
            if row.get("branch"):
                run_branches.add(str(row["branch"]))
            ap_repos = ((row.get("start_args") or {}).get("autopilot") or {}).get("repos")
            if isinstance(ap_repos, list):
                for entry in ap_repos:
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("clone"):
                        try:
                            run_paths.add(str(Path(entry["clone"]).expanduser().resolve()))
                        except OSError:
                            pass
                    if entry.get("branch"):
                        run_branches.add(str(entry["branch"]))
    try:
        issues = stops_store.load_issues(sr)
    except Exception as exc:  # noqa: BLE001
        raise WorktreeGcError(f"cannot load stops issues: {type(exc).__name__}: {exc}", "state") from exc
    for ref_key, issue in issues.items():
        if stops_store.is_done(issue) or (issue.get("work") or {}).get("closed"):
            continue
        has_sessions = bool(issue.get("sessions"))
        has_active_work = bool(issue.get("work") and not issue["work"].get("closed"))
        if not has_sessions and not has_active_work:
            continue
        is_draft_cwd = _is_draft_cwd_placeholder(issue)
        target_paths = draft_stops_paths if is_draft_cwd else tracked_stops_paths
        target_branches = draft_stops_branches if is_draft_cwd else tracked_stops_branches
        target_refs = draft_stops_refs if is_draft_cwd else tracked_stops_refs
        if ref_key:
            target_refs.add(str(ref_key))
        if issue.get("ref"):
            target_refs.add(str(issue["ref"]))
        for sess in issue.get("sessions") or []:
            if sess.get("cwd"):
                try:
                    target_paths.add(str(Path(sess["cwd"]).expanduser().resolve()))
                except OSError:
                    pass
            if sess.get("branch"):
                target_branches.add(str(sess["branch"]))
    return {
        "run_paths": run_paths,
        "run_branches": run_branches,
        "tracked_stops_paths": tracked_stops_paths,
        "tracked_stops_branches": tracked_stops_branches,
        "tracked_stops_refs": tracked_stops_refs,
        "draft_stops_paths": draft_stops_paths,
        "draft_stops_branches": draft_stops_branches,
        "draft_stops_refs": draft_stops_refs,
    }


def _is_active(
    path: Path,
    branch: str | None,
    active_paths: set[str],
    active_branches: set[str],
    *,
    extra_branches: tuple[str | None, ...] = (),
    issue_refs: tuple[str | None, ...] = (),
    active_issue_refs: set[str] | None = None,
) -> bool:
    try:
        res = str(path.resolve())
    except OSError:
        return True  # fail closed if path cannot be resolved
    res_norm = "/" if res == "/" else res.rstrip(os.sep)
    prefix = "/" if res_norm == "/" else res_norm + os.sep
    for ap in active_paths:
        ap_norm = "/" if ap == "/" else ap.rstrip(os.sep)
        if ap_norm == res_norm or ap_norm.startswith(prefix):
            return True
    for b in (branch, *extra_branches):
        if b and b in active_branches:
            return True
    if active_issue_refs and any(r and str(r) in active_issue_refs for r in issue_refs):
        return True
    return False


def _is_broken_gitfile(wt_path: Path) -> tuple[bool, str | None]:
    """Return `(is_broken, reason)` when `wt_path / '.git'` is a broken gitdir pointer file.

    Fails closed `(False, None)` on unreadable files or symlinked gitdir/commondir targets.
    """
    git_marker = wt_path / ".git"
    if git_marker.is_symlink():
        return False, None
    if not git_marker.is_file():
        return False, None
    try:
        raw = git_marker.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False, None
    if not raw.startswith("gitdir:"):
        return True, "missing_gitdir_prefix"
    target_raw = raw[len("gitdir:"):].strip()
    if not target_raw:
        return True, "empty_gitdir"
    wt_gd = Path(target_raw) if os.path.isabs(target_raw) else (wt_path / target_raw)
    if wt_gd.is_symlink():
        return False, None
    if not wt_gd.is_dir():
        return True, "missing_gitdir_target"
    if not (wt_gd / "HEAD").is_file():
        return True, "missing_gitdir_head"
    commondir = wt_gd / "commondir"
    if os.path.lexists(commondir):
        if commondir.is_symlink() or not commondir.is_file():
            return False, None
        try:
            cd_raw = commondir.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return False, None
        if not cd_raw:
            return True, "empty_commondir"
        cd = Path(cd_raw) if os.path.isabs(cd_raw) else (wt_gd / cd_raw)
        if cd.is_symlink():
            return False, None
        if not cd.is_dir():
            return True, "missing_commondir_target"
    return False, None


def _is_empty_worktree_dir(path: Path) -> bool:
    """True when `path` is empty or holds only `.DS_Store` regular files."""
    if path.is_symlink() or not path.is_dir():
        return False
    try:
        with os.scandir(path) as it:
            for entry in it:
                if entry.is_symlink():
                    return False
                if entry.name == ".DS_Store" and entry.is_file(follow_symlinks=False):
                    continue
                return False
        return True
    except OSError:
        return False


def _worktree_newest_mtime(wt_path: Path, *, fresh_cutoff_ts: float | None = None) -> float:
    """Newest timestamp across own gitdir index/HEAD, HEAD commit, dirty paths, and bounded walk.

    When `fresh_cutoff_ts` is supplied, returns immediately as soon as any cheap check proves the
    worktree was touched at or after `fresh_cutoff_ts`, avoiding slow `git status` and directory
    walks on recent worktrees.
    """
    newest = 0.0

    # 1. Check own gitdir index and HEAD mtimes first (pure stat, zero subprocesses).
    git_marker = wt_path / ".git"
    own_gd: Path | None = None
    if git_marker.is_dir() and not git_marker.is_symlink():
        own_gd = git_marker
    elif git_marker.is_file() and not git_marker.is_symlink():
        try:
            raw = git_marker.read_text(encoding="utf-8", errors="replace").strip()
            if raw.startswith("gitdir:"):
                target_raw = raw[len("gitdir:"):].strip()
                cand_gd = Path(target_raw) if os.path.isabs(target_raw) else (wt_path / target_raw)
                if cand_gd.is_dir() and not cand_gd.is_symlink():
                    own_gd = cand_gd
        except OSError:
            pass
    if own_gd is not None:
        for meta_name in ("index", "HEAD"):
            mp = own_gd / meta_name
            try:
                if os.path.lexists(mp) and not mp.is_symlink():
                    st = mp.lstat()
                    if st.st_mtime > newest:
                        newest = st.st_mtime
            except OSError:
                pass
    if fresh_cutoff_ts is not None and newest >= fresh_cutoff_ts:
        return newest

    # 2. Check HEAD commit timestamp.
    log_p = _git(wt_path, "log", "-1", "--format=%ct", "HEAD", timeout=10)
    if log_p is not None and log_p.returncode == 0:
        val = log_p.stdout.strip()
        if val.isdigit():
            newest = max(newest, float(val))
    if fresh_cutoff_ts is not None and newest >= fresh_cutoff_ts:
        return newest

    # 3. Check dirty/untracked file mtimes reported by git status so deep edits are never missed.
    st_p = _git(wt_path, "status", "--porcelain", "-z", "--untracked-files=normal", timeout=10)
    if st_p is not None and st_p.returncode == 0 and st_p.stdout:
        parts = st_p.stdout.split("\0")
        i = 0
        while i < len(parts):
            rec = parts[i]
            i += 1
            if len(rec) < 4:
                continue
            status_code = rec[:2]
            rel_path = rec[3:]
            if status_code[0] in ("R", "C") and i < len(parts):
                i += 1
            if not rel_path:
                continue
            rel_parts = Path(rel_path).parts
            if rel_parts and (rel_parts[0] in ARTIFACT_DIR_NAMES or rel_parts[0] == ".git"):
                continue
            fp = wt_path / rel_path
            try:
                if os.path.lexists(fp) and not fp.is_symlink():
                    st = fp.lstat()
                    if st.st_mtime > newest:
                        newest = st.st_mtime
                        if fresh_cutoff_ts is not None and newest >= fresh_cutoff_ts:
                            return newest
            except OSError:
                pass

    seen = 0
    stack: list[tuple[Path, int]] = [(wt_path, 0)]
    while stack and seen < MAX_WALK_ENTRIES:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if seen >= MAX_WALK_ENTRIES:
                        break
                    seen += 1
                    if entry.is_symlink():
                        continue
                    if entry.name == ".git" or entry.name in ARTIFACT_DIR_NAMES:
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if depth < MAX_WALK_DEPTH:
                                stack.append((Path(entry.path), depth + 1))
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            if st.st_mtime > newest:
                                newest = st.st_mtime
                                if fresh_cutoff_ts is not None and newest >= fresh_cutoff_ts:
                                    return newest
                    except OSError:
                        continue
        except OSError:
            continue

    if newest == 0.0:
        try:
            newest = wt_path.lstat().st_mtime
        except OSError:
            pass
    return newest


def _idle_age_s(wt_path: Path, now: dt.datetime, *, fresh_threshold_s: float | None = None) -> float:
    fresh_cutoff_ts = (now.timestamp() - fresh_threshold_s) if fresh_threshold_s is not None else None
    newest = _worktree_newest_mtime(wt_path, fresh_cutoff_ts=fresh_cutoff_ts)
    if newest <= 0.0:
        return 0.0
    return max(0.0, now.timestamp() - newest)


def _is_main_checkout(
    path: Path,
    main_repo_roots: set[str],
    *,
    sr: Path | None = None,
    bindings: dict[str, dict[str, Any]] | None = None,
) -> bool:
    try:
        res = str(path.resolve())
    except OSError:
        return True
    if res in main_repo_roots:
        return True
    git_marker = path / ".git"
    if git_marker.is_dir() and not git_marker.is_symlink():
        proc = _git(path, "worktree", "list", "--porcelain", "-z", timeout=10)
        if proc is None or proc.returncode != 0:
            return True  # fail closed on git error
        wt_count = sum(1 for blk in proc.stdout.split("\0\0") if any(ln.startswith("worktree ") for ln in blk.split("\0")))
        if wt_count > 1:
            return True
        if _is_autopilot_clone_dir(sr, path):
            return False
        bound_rec = bindings.get(res) if bindings is not None else None
        if isinstance(bound_rec, dict):
            if _valid_parent_repo_path(sr, path, bound_rec.get("parent_repo") or bound_rec.get("repo")) is not None:
                return False
        return True
    return False


def _resolve_repo_for_entry(
    entry_path: Path,
    bindings: dict[str, dict[str, Any]],
    registered_repos: list[Path],
    *,
    sr: Path | None = None,
    reg_origins: dict[str, str | None] | None = None,
) -> tuple[Path | None, bool, str | None]:
    """Return `(distinct_parent_repo, is_linked_worktree, branch)` for a worktree or standalone clone."""
    try:
        entry_res = entry_path.resolve()
    except OSError:
        return None, False, None

    git_marker = entry_path / ".git"
    if git_marker.is_symlink() or not git_marker.exists():
        return None, False, None

    br_p = _git(entry_path, "symbolic-ref", "--short", "-q", "HEAD", timeout=10)
    branch = br_p.stdout.strip() if br_p is not None and br_p.returncode == 0 and br_p.stdout.strip() else None

    if git_marker.is_file():
        common = _git(entry_path, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=10)
        if common is not None and common.returncode == 0 and common.stdout.strip():
            common_dir = Path(common.stdout.strip()).resolve()
            repo = common_dir.parent if common_dir.name == ".git" else common_dir
            if repo != entry_res and repo.is_dir():
                return repo, True, branch
        return None, True, branch

    # Standalone clone inside a worktree root.
    bound = bindings.get(str(entry_res)) or {}
    bound_parent = _valid_parent_repo_path(
        sr, entry_path, bound.get("parent_repo") or bound.get("repo"), check_git=True
    )
    if bound_parent is not None:
        return bound_parent, False, branch

    origin_p = _git(entry_path, "remote", "get-url", "origin", timeout=10)
    if origin_p is not None and origin_p.returncode == 0 and origin_p.stdout.strip():
        url = origin_p.stdout.strip()
        local_url = url[len("file://"):] if url.startswith("file://") else url
        if "://" not in local_url:
            local_parent = _valid_parent_repo_path(sr, entry_path, local_url, check_git=True)
            if local_parent is not None:
                return local_parent, False, branch
        for reg in registered_repos:
            try:
                reg_res = reg.resolve()
                if reg_res == entry_res or _is_autopilot_clone_dir(sr, reg_res):
                    continue
                reg_key = str(reg_res)
                if reg_origins is not None and reg_key in reg_origins:
                    origin_val = reg_origins[reg_key]
                else:
                    reg_origin = _git(reg_res, "remote", "get-url", "origin", timeout=10)
                    origin_val = (
                        reg_origin.stdout.strip()
                        if reg_origin is not None and reg_origin.returncode == 0
                        else None
                    )
                    if reg_origins is not None:
                        reg_origins[reg_key] = origin_val
                if origin_val == url:
                    return reg_res, False, branch
            except OSError:
                continue

    return None, False, branch


def _binding_refs(binding: dict[str, Any]) -> tuple[str | None, ...]:
    """Return canonical `work_item_ref` plus any legacy binding ref keys."""
    return (
        binding.get("work_item_ref"),
        binding.get("issue_ref"),
        binding.get("iteration_ref"),
        binding.get("intake_ref"),
    )


def _binding_primary_ref(binding: dict[str, Any]) -> str | None:
    return (
        binding.get("work_item_ref")
        or binding.get("issue_ref")
        or binding.get("iteration_ref")
        or binding.get("intake_ref")
    )


def _is_settled_in_db(binding: dict[str, Any], work_index: ready_reconcile._WorkIndex, db: Any) -> tuple[bool, str | None]:
    for ref in _binding_refs(binding):
        if not ref:
            continue
        info = work_index.lookup(str(ref))
        for st in (info.get("work_item_status"), info.get("intake_status"), info.get("iteration_status")):
            if st in SETTLED_WORK_STATUSES:
                return True, str(st)
        if db is not None and not callable(db):
            try:
                rec = db.get(str(ref))
                if isinstance(rec, dict):
                    data = rec.get("data") or {}
                    st = data.get("status") or data.get("state")
                    if st in SETTLED_WORK_STATUSES:
                        return True, str(st)
            except Exception:  # noqa: BLE001
                pass
    return False, None


def _is_branch_merged(
    wt_path: Path,
    repo_path: Path | None,
    is_linked: bool,
) -> tuple[bool, str | None]:
    """True when `wt_path`'s HEAD is an ancestor of trunk in `repo_path`."""
    if repo_path is None:
        return False, None
    target_refs = ready_reconcile._default_refs(repo_path)
    if not target_refs:
        return False, None
    hd_p = _git(wt_path, "rev-parse", "--verify", "-q", "HEAD^{commit}", timeout=10)
    if hd_p is None or hd_p.returncode != 0 or not hd_p.stdout.strip():
        return False, None
    head_sha = hd_p.stdout.strip()
    if is_linked:
        for ref in target_refs:
            anc = _git(repo_path, "merge-base", "--is-ancestor", head_sha, ref, timeout=10)
            if anc is not None and anc.returncode == 0:
                return True, ref
        return False, None
    # Standalone clone: verify repo_path also holds `head_sha` and it is an ancestor of a trunk ref.
    chk = _git(repo_path, "cat-file", "-e", f"{head_sha}^{{commit}}", timeout=10)
    if chk is None or chk.returncode != 0:
        return False, None
    for ref in target_refs:
        anc = _git(repo_path, "merge-base", "--is-ancestor", head_sha, ref, timeout=10)
        if anc is not None and anc.returncode == 0:
            return True, ref
    return False, None


def _save_linked_head_ref(repo_path: Path, slug: str, head_sha: str) -> str | None:
    """Pin an unmerged linked worktree HEAD commit into `refs/loome/saved/worktree/<slug>` and verify."""
    base = SAVED_WORKTREE_PREFIX + _slug(slug)
    for n in range(1, 10):
        ref = base if n == 1 else f"{base}-{n}"
        existing = _git(repo_path, "rev-parse", "--verify", "-q", ref, timeout=10)
        if existing is not None and existing.returncode == 0:
            if existing.stdout.strip() == head_sha:
                return ref
            continue
        upd = _git(repo_path, "update-ref", ref, head_sha, "0" * 40, timeout=15)
        chk = _git(repo_path, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", timeout=10)
        if upd is not None and upd.returncode == 0 and chk is not None and chk.returncode == 0 and chk.stdout.strip() == head_sha:
            return ref
        return None
    return None


def _checked_out_branches(repo_path: Path) -> set[str] | None:
    """Return checked-out branch names across `repo_path`'s worktrees, or None on git error."""
    proc = _git(repo_path, "worktree", "list", "--porcelain", "-z", timeout=10)
    if proc is None or proc.returncode != 0:
        return None
    branches: set[str] = set()
    for block in proc.stdout.split("\0\0"):
        for line in block.split("\0"):
            if line.startswith("branch refs/heads/"):
                branches.add(line[len("branch refs/heads/"):])
    return branches


def _save_worktree_to_ref(
    wt_path: Path,
    repo_path: Path | None,
    slug: str,
    *,
    branch: str | None = None,
    is_linked: bool = False,
    is_dirty: bool = False,
) -> dict[str, Any]:
    """Save uncommitted/unmerged work into a verified private ref in `repo_path` before trashing."""
    if repo_path is None or not repo_path.is_dir():
        return {"ok": False, "reason": "no_distinct_repo"}
    try:
        if repo_path.resolve() == wt_path.resolve():
            return {"ok": False, "reason": "no_distinct_repo"}
    except OSError:
        return {"ok": False, "reason": "no_distinct_repo"}

    import autopilot  # lazy import to avoid circular dependency

    try:
        res = autopilot._save_clone_work(
            slug,
            str(repo_path),
            str(wt_path),
            brought_back=False,
            ref_prefix=SAVED_WORKTREE_PREFIX,
        )
    except autopilot._SaveError as exc:
        return {"ok": False, "reason": exc.code, "error": str(exc)}

    if res.get("state") == "saved":
        ref = res.get("ref")
        chk = _git(repo_path, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", timeout=10) if ref else None
        if chk is None or chk.returncode != 0 or not chk.stdout.strip():
            return {"ok": False, "reason": "verify_failed"}
        return {"ok": True, **res}

    # For a clean linked worktree with unmerged commits, `_save_clone_work` sees the branch tip
    # inside the shared `common_git_dir` as already present in `repo_path`. Pin HEAD to a
    # private ref if it is not yet reachable from trunk or another surviving ref.
    if is_linked:
        hd_p = _git(wt_path, "rev-parse", "--verify", "-q", "HEAD^{commit}", timeout=10)
        if hd_p is None or hd_p.returncode != 0 or not hd_p.stdout.strip():
            sym_p = _git(wt_path, "symbolic-ref", "-q", "HEAD", timeout=10)
            if sym_p is not None and sym_p.returncode == 0 and not is_dirty:
                return {"ok": True, "state": "nothing"}
            return {"ok": False, "reason": "head_unreadable"}
        head_sha = hd_p.stdout.strip()
        merged, _ = _is_branch_merged(wt_path, repo_path, True)
        if not merged and not ready_reconcile._commit_reachable_in_repo(
            repo_path, head_sha, exclude_branch=branch
        ):
            ref = _save_linked_head_ref(repo_path, slug, head_sha)
            if not ref:
                return {"ok": False, "reason": "save_ref_failed"}
            return {"ok": True, "state": "saved", "ref": ref, "commit": head_sha, "files": 0}

    return {"ok": True, "state": "nothing"}


def _has_in_progress_or_unreadable(dirty_files: list[str]) -> bool:
    return any(
        f in ("<unreadable>", "<gitdir_unreadable>") or f.startswith("<in_progress:")
        for f in dirty_files
    )


def _is_linked_worktree_locked(wt_path: Path) -> bool:
    """True (fail-closed) when a linked worktree has `<gitdir>/locked` or gitdir cannot be read."""
    git_marker = wt_path / ".git"
    if git_marker.is_symlink() or not git_marker.is_file():
        return True
    try:
        raw = git_marker.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return True
    if not raw.startswith("gitdir:"):
        return True
    target_raw = raw[len("gitdir:"):].strip()
    if not target_raw:
        return True
    gd = Path(target_raw) if os.path.isabs(target_raw) else (wt_path / target_raw)
    if gd.is_symlink() or not gd.is_dir():
        return True
    return os.path.lexists(gd / "locked")


def _standalone_has_unsaved_refs(wt_path: Path, repo_path: Path | None) -> tuple[bool, str | None]:
    """Read-only check whether a standalone clone has unsaved commits across branches, tags, or stashes."""
    if repo_path is None or not repo_path.is_dir():
        return True, "no_distinct_repo"
    try:
        if repo_path.resolve() == wt_path.resolve():
            return True, "no_distinct_repo"
    except OSError:
        return True, "no_distinct_repo"

    import autopilot  # lazy import to avoid circular dependency

    try:
        c = autopilot._Clone(str(wt_path), Path("/dev/null"))
        lost = autopilot._unsaved(c, str(repo_path), handled_head=False)
        return bool(lost.get("tips")), None
    except autopilot._SaveError as exc:
        return True, exc.code


def _is_branch_protected_gc(repo_path: Path | None, branch: str | None, delivery_cfg: dict | None = None) -> bool:
    if not branch:
        return False
    if branch.lower() in PROTECTED_BRANCHES:
        return True
    if delivery_cfg is not None:
        repo_name = repo_path.name if repo_path is not None else ""
        return store_model.is_branch_protected(repo_name, branch, delivery_cfg)
    return False


def _reclaim_worktree(
    sr: Path,
    wt_path: Path,
    repo_path: Path | None,
    branch: str | None,
    is_linked: bool,
    *,
    slug: str,
    allow_dirty_save: bool,
    apply: bool,
    trasher: Callable[[Path], Any] | None,
    reason: str,
    pass_name: str,
    affected_repos: set[Path],
    work_item_ref: str | None = None,
    delivery_cfg: dict | None = None,
) -> tuple[str, dict[str, Any]]:
    """Reclaim one non-active, non-main worktree safely. Returns `(bucket, entry)`."""
    base_entry: dict[str, Any] = {
        "path": str(wt_path),
        "repo": str(repo_path) if repo_path else None,
        "branch": branch,
        "reason": reason,
        "pass": pass_name,
    }
    if work_item_ref:
        base_entry["work_item_ref"] = work_item_ref

    is_dirty, dirty_files = ready_reconcile._worktree_dirty(wt_path)
    if _has_in_progress_or_unreadable(dirty_files):
        return "skipped", {
            **base_entry,
            "skip_reason": "in_progress_or_unreadable",
            "dirty_files": dirty_files,
        }

    is_merged, merged_into = _is_branch_merged(wt_path, repo_path, is_linked)
    has_unsaved_refs = False
    if not is_linked and not is_dirty and is_merged:
        has_unsaved_refs, _unsaved_err = _standalone_has_unsaved_refs(wt_path, repo_path)
    is_clean_merged = (not is_dirty) and is_merged and (is_linked or not has_unsaved_refs)

    if not is_clean_merged and not allow_dirty_save:
        return "skipped", {
            **base_entry,
            "skip_reason": "dirty_unsettled",
            "dirty_files": dirty_files,
        }

    if is_linked and _is_linked_worktree_locked(wt_path):
        return "skipped", {
            **base_entry,
            "skip_reason": "worktree_locked",
        }

    if not apply:
        return "reclaimed", {
            **base_entry,
            "action": "remove" if is_clean_merged else "save_and_trash",
            "applied": False,
        }

    saved_ref: str | None = None
    if is_clean_merged and is_linked and repo_path is not None:
        _watchman_watch_del(wt_path)
        rm = _git(repo_path, "worktree", "remove", str(wt_path), timeout=60)
        if rm is None or rm.returncode != 0:
            return "skipped", {
                **base_entry,
                "skip_reason": "worktree_remove_failed",
                "error": (rm.stderr if rm else "git error").strip()[:200],
            }
        branch_deleted = False
        if branch and not _is_branch_protected_gc(repo_path, branch, delivery_cfg):
            checked_out = _checked_out_branches(repo_path)
            if checked_out is not None and branch not in checked_out:
                branch_deleted = ready_reconcile._delete_branch_safely(
                    repo_path, branch, ancestor_ref=merged_into, force=False
                )
        unbound = worktree_bind.unbind_worktree(sr, wt_path)["unbound"]
        affected_repos.add(repo_path)
        return "reclaimed", {
            **base_entry,
            "action": "remove",
            "applied": True,
            "branch_deleted": branch_deleted,
            "unbound": unbound,
        }

    # Standalone clones (even with clean/merged HEAD) and dirty/unmerged linked worktrees:
    # always verify/save any unsaved branches, tags, stashes, or working-tree edits before trashing.
    save_res = _save_worktree_to_ref(
        wt_path, repo_path, slug, branch=branch, is_linked=is_linked, is_dirty=is_dirty
    )
    if not save_res.get("ok"):
        return "skipped", {
            **base_entry,
            "skip_reason": save_res.get("reason") or "save_failed",
            **({"error": save_res["error"]} if save_res.get("error") else {}),
        }
    if is_dirty and save_res.get("state") != "saved":
        return "skipped", {
            **base_entry,
            "skip_reason": "dirty_not_saved",
            "dirty_files": dirty_files,
        }
    if save_res.get("state") == "saved":
        saved_ref = save_res.get("ref")

    _watchman_watch_del(wt_path)
    ok_tr, tr_err = _trash_path(wt_path, trasher=trasher)
    if not ok_tr:
        return "skipped", {
            **base_entry,
            "skip_reason": tr_err or "trash_failed",
            **({"saved_ref": saved_ref} if saved_ref else {}),
        }

    if repo_path is not None and is_linked:
        _git(repo_path, "worktree", "prune", timeout=30)
        affected_repos.add(repo_path)

    branch_deleted = False
    if is_linked and repo_path is not None and branch and not _is_branch_protected_gc(repo_path, branch, delivery_cfg):
        checked_out = _checked_out_branches(repo_path)
        if checked_out is not None and branch not in checked_out:
            if is_merged:
                branch_deleted = ready_reconcile._delete_branch_safely(
                    repo_path, branch, ancestor_ref=merged_into, force=False
                )
            elif saved_ref is not None:
                anc = _git(repo_path, "merge-base", "--is-ancestor", f"refs/heads/{branch}", saved_ref, timeout=10)
                if anc is not None and anc.returncode == 0:
                    branch_deleted = ready_reconcile._delete_branch_safely(repo_path, branch, force=True)

    unbound = worktree_bind.unbind_worktree(sr, wt_path)["unbound"]
    action = "remove" if (is_clean_merged and saved_ref is None) else "save_and_trash"
    return "reclaimed", {
        **base_entry,
        "action": action,
        "applied": True,
        "branch_deleted": branch_deleted,
        "unbound": unbound,
        **({"saved_ref": saved_ref} if saved_ref else {}),
    }


def _validate_positive_days(val: Any, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise WorktreeGcError(f"{name} must be a positive finite number", "usage")
    f = float(val)
    if not math.isfinite(f) or f <= 0:
        raise WorktreeGcError(f"{name} must be a positive finite number", "usage")
    return f


def _discover_root_candidates(root: Path) -> tuple[list[Path], list[Path]]:
    """Collect depth-1 and depth-2 worktree candidates under `root`, plus depth-1 group containers.

    Stops descending as soon as `.git` is seen; never follows symlinks.
    """
    candidates: list[Path] = []
    group_dirs: list[Path] = []
    try:
        children = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError:
        return candidates, group_dirs
    for entry in children:
        if entry.name.startswith("."):
            continue
        entry_path = Path(entry.path)
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            continue
        if os.path.lexists(entry_path / ".git") or _is_empty_worktree_dir(entry_path):
            candidates.append(entry_path)
            continue
        # Non-git container dir (e.g. `<root>/<group>/<wt>`): scan depth-2 immediate subdirs.
        group_dirs.append(entry_path)
        try:
            sub_children = sorted(os.scandir(entry_path), key=lambda e: e.name)
        except OSError:
            continue
        for sub in sub_children:
            if sub.name.startswith("."):
                continue
            sub_path = Path(sub.path)
            if sub.is_symlink() or not sub.is_dir(follow_symlinks=False):
                continue
            candidates.append(sub_path)
    return candidates, group_dirs


def _is_protected_root(path: Path, discovered_roots: list[Path], main_repo_roots: set[str]) -> bool:
    """True when `path` is a discovered root, a parent of one, or a main repository root."""
    try:
        res = path.resolve()
    except OSError:
        return True
    if str(res) in main_repo_roots:
        return True
    for dr in discovered_roots:
        if res == dr or res in dr.parents:
            return True
    return False


def _group_dir_becomes_empty(group_dir: Path, planned_removed: set[str]) -> bool:
    if group_dir.is_symlink() or not group_dir.is_dir():
        return False
    try:
        with os.scandir(group_dir) as it:
            for entry in it:
                if entry.is_symlink():
                    return False
                if entry.name == ".DS_Store" and entry.is_file(follow_symlinks=False):
                    continue
                try:
                    res = str(Path(entry.path).resolve())
                except OSError:
                    return False
                if res not in planned_removed:
                    return False
        return True
    except OSError:
        return False


def _tmp_entry_newest_mtime(entry_path: Path, dir_mtime: float) -> float:
    """Newest mtime of `entry_path` and up to 64 direct non-symlink children (pure stat)."""
    newest = dir_mtime
    seen = 0
    try:
        with os.scandir(entry_path) as it:
            for child in it:
                if seen >= 64:
                    break
                seen += 1
                if child.is_symlink():
                    continue
                try:
                    st = child.stat(follow_symlinks=False)
                    if st.st_mtime > newest:
                        newest = st.st_mtime
                except OSError:
                    continue
    except OSError:
        pass
    return newest


def cleanup_stale_tmp_dirs(
    *,
    tmp_root: Path | str | None = None,
    stale_hours: float = DEFAULT_TMP_STALE_HOURS,
    now: dt.datetime | None = None,
    dry_run: bool = False,
    active_paths: set[str] | None = None,
    main_repo_roots: set[str] | None = None,
    trasher: Callable[[Path], Any] | None = None,
    budget_s: float | None = None,
    max_actions: int | None = None,
    deadline: float | None = None,
    prior_actions: int = 0,
) -> dict[str, Any]:
    """Bounded cleanup of orphaned stale `loome-*` temp directories under `$TMPDIR`.

    Matches only directories prefixed by `STALE_TMP_PREFIXES`, refuses symlinks and active paths,
    and enforces `stale_hours`, `budget_s`/`deadline`, `max_actions`, and `dry_run`.
    """
    eff_hours = _validate_positive_days(stale_hours, "tmp_stale_hours")
    eff_deadline = deadline
    if eff_deadline is None and budget_s is not None:
        if isinstance(budget_s, bool) or not isinstance(budget_s, (int, float)) or not math.isfinite(float(budget_s)) or float(budget_s) < 0:
            raise WorktreeGcError("budget_s must be a finite non-negative number or None", "usage")
        if float(budget_s) > 0:
            eff_deadline = time.monotonic() + float(budget_s)
    if max_actions is not None:
        if isinstance(max_actions, bool) or not isinstance(max_actions, int) or max_actions < 1:
            raise WorktreeGcError("max_actions must be a positive integer or None", "usage")

    if tmp_root is not None:
        root_dir = Path(tmp_root)
    else:
        env_tmp = os.environ.get("TMPDIR", "").strip()
        root_dir = Path(env_tmp) if env_tmp else Path(tempfile.gettempdir())

    removed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    stop_reason: str | None = None
    if not root_dir.is_dir():
        return {"removed": removed, "skipped": skipped, "partial": False, "stop_reason": None}
    try:
        root_res = root_dir.resolve()
    except OSError:
        return {"removed": removed, "skipped": skipped, "partial": False, "stop_reason": None}

    now_ts = _utcnow(now).timestamp()
    if tmp_root is None:
        # Never let a synthetic future clock delete live host temp directories.
        now_ts = min(now_ts, time.time())
    stale_threshold_s = eff_hours * 3600.0
    protected_active = active_paths or set()
    protected_mains = main_repo_roots or set()

    try:
        with os.scandir(root_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        return {"removed": removed, "skipped": skipped, "partial": False, "stop_reason": None}

    for entry in entries:
        matched_prefix = next((p for p in STALE_TMP_PREFIXES if entry.name.startswith(p)), None)
        if matched_prefix is None:
            continue
        if max_actions is not None and (prior_actions + len(removed)) >= max_actions:
            stop_reason = "max_actions"
            break
        if eff_deadline is not None and time.monotonic() >= eff_deadline:
            stop_reason = "budget_s"
            break

        entry_path = Path(entry.path)
        if entry.is_symlink():
            skipped.append({"path": str(entry_path), "skip_reason": "symlink", "pass": "tmp_cleanup"})
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            entry_res = entry_path.resolve()
        except OSError:
            continue
        if entry_res.parent != root_res:
            skipped.append({"path": str(entry_path), "skip_reason": "outside_tmp_root", "pass": "tmp_cleanup"})
            continue
        if str(entry_res) in protected_mains or _is_active(entry_path, None, protected_active, set()):
            skipped.append({"path": str(entry_res), "skip_reason": "active", "pass": "tmp_cleanup"})
            continue

        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        newest_mtime = _tmp_entry_newest_mtime(entry_path, st.st_mtime)
        age_s = max(0.0, now_ts - newest_mtime)
        if age_s <= stale_threshold_s:
            continue

        if dry_run:
            removed.append({
                "path": str(entry_res),
                "prefix": matched_prefix,
                "age_hours": round(age_s / 3600.0, 2),
                "applied": False,
            })
            continue

        if trasher is not None:
            ok_tr, tr_err = _trash_path(entry_path, trasher=trasher)
            if not ok_tr:
                skipped.append({
                    "path": str(entry_res),
                    "skip_reason": tr_err or "trash_failed",
                    "pass": "tmp_cleanup",
                })
                continue
        else:
            try:
                if entry_path.is_symlink():
                    skipped.append({"path": str(entry_res), "skip_reason": "symlink", "pass": "tmp_cleanup"})
                    continue
                shutil.rmtree(entry_path)
            except OSError as exc:
                skipped.append({
                    "path": str(entry_res),
                    "skip_reason": f"remove_failed:{type(exc).__name__}",
                    "pass": "tmp_cleanup",
                })
                continue

        removed.append({
            "path": str(entry_res),
            "prefix": matched_prefix,
            "age_hours": round(age_s / 3600.0, 2),
            "applied": True,
        })

    return {
        "removed": removed,
        "skipped": skipped,
        "partial": stop_reason is not None,
        "stop_reason": stop_reason,
    }


def gc(
    state_root: Path | str,
    *,
    db: Any = None,
    apply: bool = False,
    now: dt.datetime | None = None,
    roots: list[str | Path] | None = None,
    config: dict[str, Any] | None = None,
    adapters_root: Path | None = None,
    trasher: Callable[[Path], Any] | None = None,
    home: Path | None = None,
    stale_days: float | None = None,
    artifact_strip_days: float | None = None,
    cmd_wrapper: Callable[[list[str]], list[str]] | None = None,
    delivery_cfg: dict | None = None,
    budget_s: float | None = None,
    max_actions: int | None = None,
    tmp_root: Path | str | None = None,
    tmp_stale_hours: float | None = None,
) -> dict[str, Any]:
    """Run worktree lifecycle reclamation, periodic GC, and stale temp dir cleanup."""
    sr = Path(state_root)
    ts = _utcnow(now)
    cfg = _load_cfg(sr, config)
    token = _CMD_WRAPPER.set(cmd_wrapper)
    try:
        return _gc_inner(
            sr, ts=ts, cfg=cfg, db=db, apply=apply, roots=roots,
            adapters_root=adapters_root, trasher=trasher, home=home,
            stale_days=stale_days, artifact_strip_days=artifact_strip_days,
            delivery_cfg=delivery_cfg, budget_s=budget_s, max_actions=max_actions,
            tmp_root=tmp_root, tmp_stale_hours=tmp_stale_hours,
        )
    finally:
        _CMD_WRAPPER.reset(token)


def _gc_inner(
    sr: Path,
    *,
    ts: dt.datetime,
    cfg: dict[str, Any],
    db: Any = None,
    apply: bool = False,
    roots: list[str | Path] | None = None,
    adapters_root: Path | None = None,
    trasher: Callable[[Path], Any] | None = None,
    home: Path | None = None,
    stale_days: float | None = None,
    artifact_strip_days: float | None = None,
    delivery_cfg: dict | None = None,
    budget_s: float | None = None,
    max_actions: int | None = None,
    tmp_root: Path | str | None = None,
    tmp_stale_hours: float | None = None,
) -> dict[str, Any]:
    wgc_cfg = cfg.get("worktree_gc") if isinstance(cfg.get("worktree_gc"), dict) else {}

    eff_stale_days = _validate_positive_days(
        stale_days if stale_days is not None else wgc_cfg.get("stale_days", DEFAULT_STALE_DAYS),
        "stale_days",
    )
    eff_artifact_days = _validate_positive_days(
        artifact_strip_days
        if artifact_strip_days is not None
        else wgc_cfg.get("artifact_strip_days", DEFAULT_ARTIFACT_STRIP_DAYS),
        "artifact_strip_days",
    )
    eff_budget_s: float | None = None
    if budget_s is not None:
        if isinstance(budget_s, bool) or not isinstance(budget_s, (int, float)) or not math.isfinite(float(budget_s)) or float(budget_s) < 0:
            raise WorktreeGcError("budget_s must be a finite non-negative number or None", "usage")
        if float(budget_s) > 0:
            eff_budget_s = float(budget_s)
    eff_max_actions: int | None = None
    if max_actions is not None:
        if isinstance(max_actions, bool) or not isinstance(max_actions, int) or max_actions < 1:
            raise WorktreeGcError("max_actions must be a positive integer or None", "usage")
        eff_max_actions = max_actions
    deadline = (time.monotonic() + eff_budget_s) if eff_budget_s is not None else None
    fresh_threshold_s = min(eff_artifact_days, eff_stale_days) * 86400.0
    reg_origins: dict[str, str | None] = {}
    stop_reason: str | None = None

    bindings = _load_bindings_strict(sr)
    discovered_roots, main_repo_roots, registered_repos = discover_roots(
        sr,
        roots=roots,
        config=cfg,
        adapters_root=adapters_root,
        home=home,
        bindings=bindings,
    )
    active_state = _collect_active_state(sr)
    run_parent_by_clone, run_parent_by_id = _collect_run_parent_repos(sr)
    strict_active_paths = active_state["run_paths"] | active_state["tracked_stops_paths"]
    strict_active_branches = active_state["run_branches"] | active_state["tracked_stops_branches"]
    strict_active_refs = active_state["tracked_stops_refs"]
    draft_stops_paths = active_state["draft_stops_paths"]
    draft_stops_branches = active_state["draft_stops_branches"]
    draft_stops_refs = active_state["draft_stops_refs"]
    active_paths = strict_active_paths | draft_stops_paths
    active_branches = strict_active_branches | draft_stops_branches
    active_issue_refs = strict_active_refs | draft_stops_refs
    work_index = ready_reconcile._WorkIndex(db)

    reclaimed: list[dict[str, Any]] = []
    artifacts_stripped: list[dict[str, Any]] = []
    broken_removed: list[dict[str, Any]] = []
    empty_removed: list[dict[str, Any]] = []
    tmp_removed: list[dict[str, Any]] = []
    unbound_stale: list[dict[str, Any]] = []
    bindings_repaired: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    handled_paths: set[str] = set()
    deferred_dirty_unsettled: dict[str, dict[str, Any]] = {}
    affected_repos: set[Path] = set()
    planned_removed: set[str] = set()

    def _check_budget() -> bool:
        nonlocal stop_reason
        if stop_reason is not None:
            return True
        if eff_max_actions is not None:
            done = (
                len(reclaimed)
                + len(artifacts_stripped)
                + len(broken_removed)
                + len(empty_removed)
                + len(tmp_removed)
            )
            if done >= eff_max_actions:
                stop_reason = "max_actions"
                return True
        if deadline is not None and time.monotonic() >= deadline:
            stop_reason = "budget_s"
            return True
        return False

    # Pass 1: Settled / merged bound worktrees (`worktree_bindings.json`)
    for bound_key, binding in sorted(bindings.items()):
        if _check_budget():
            break
        wt_path = Path(binding.get("path") or bound_key)
        if wt_path.is_symlink():
            skipped.append({"path": str(wt_path), "skip_reason": "symlink", "pass": "bound"})
            continue

        if not os.path.lexists(wt_path):
            if apply:
                worktree_bind.unbind_worktree(sr, wt_path)
            unbound_stale.append({
                "path": str(wt_path),
                "work_item_ref": _binding_primary_ref(binding),
                "reason": "missing_path",
                "applied": bool(apply),
            })
            continue

        if not wt_path.is_dir():
            skipped.append({"path": str(wt_path), "skip_reason": "not_directory", "pass": "bound"})
            continue

        wt_res = str(wt_path.resolve())
        if _is_main_checkout(wt_path, main_repo_roots, sr=sr, bindings=bindings):
            handled_paths.add(wt_res)
            skipped.append({"path": wt_res, "skip_reason": "main_checkout", "pass": "bound"})
            continue

        broken, _broken_reason = _is_broken_gitfile(wt_path)
        if broken:
            # Let Pass 2 handle broken pointers if under a discovered root (or unbind if missing).
            continue

        git_marker = wt_path / ".git"
        if git_marker.is_symlink():
            handled_paths.add(wt_res)
            skipped.append({"path": wt_res, "skip_reason": "symlink", "pass": "bound"})
            continue
        if _is_empty_worktree_dir(wt_path) or not os.path.lexists(git_marker):
            # Defer emptied or non-git bound dirs to Pass 2 instead of mislabeling as orphan_clone.
            continue

        is_self_ref = _is_binding_self_ref(binding, wt_res)
        repo_path, is_linked, live_branch = _resolve_repo_with_runs(
            wt_path, wt_res, binding, bindings, registered_repos,
            run_parent_by_clone, run_parent_by_id, sr=sr, reg_origins=reg_origins,
        )
        ws_kind = "linked_worktree" if is_linked else "standalone_clone"
        needs_repair = is_self_ref or (
            repo_path is not None and not binding.get("parent_repo")
        ) or (not binding.get("workspace_kind"))
        bound_branch = binding.get("branch")
        work_item_refs = _binding_refs(binding)
        primary_ref = _binding_primary_ref(binding)

        def _maybe_repair_binding() -> None:
            if not needs_repair:
                return
            applied_rep = False
            if apply:
                try:
                    res_rep = worktree_bind.update_binding_metadata(
                        sr,
                        wt_path,
                        parent_repo=repo_path,
                        workspace_kind=ws_kind,
                        clear_self_ref=(repo_path is None and is_self_ref),
                    )
                    applied_rep = bool(res_rep.get("updated"))
                    if isinstance(res_rep.get("binding"), dict):
                        bindings[wt_res] = res_rep["binding"]
                except worktree_bind.WorktreeBindError:
                    applied_rep = False
            bindings_repaired.append({
                "path": wt_res,
                "parent_repo": str(repo_path) if repo_path else None,
                "workspace_kind": ws_kind,
                "cleared_self_ref": bool(is_self_ref),
                "applied": applied_rep,
            })

        if _is_active(
            wt_path,
            live_branch,
            strict_active_paths,
            strict_active_branches,
            extra_branches=(bound_branch,),
            issue_refs=work_item_refs,
            active_issue_refs=strict_active_refs,
        ):
            _maybe_repair_binding()
            handled_paths.add(wt_res)
            skipped.append({"path": wt_res, "skip_reason": "active", "pass": "bound"})
            continue

        is_settled, settled_status = _is_settled_in_db(binding, work_index, db)
        # When not settled in loome.db, an untracked draft cwd-only stops entry still protects it.
        if not is_settled and _is_active(
            wt_path,
            live_branch,
            draft_stops_paths,
            draft_stops_branches,
            extra_branches=(bound_branch,),
            issue_refs=work_item_refs,
            active_issue_refs=draft_stops_refs,
        ):
            _maybe_repair_binding()
            handled_paths.add(wt_res)
            skipped.append({"path": wt_res, "skip_reason": "active", "pass": "bound"})
            continue

        if repo_path is None and not is_linked:
            _maybe_repair_binding()
            handled_paths.add(wt_res)
            skipped.append({
                "path": wt_res,
                "repo": None,
                "branch": live_branch,
                "skip_reason": "orphan_clone",
                "pass": "bound",
                **({"work_item_ref": primary_ref} if primary_ref else {}),
            })
            continue

        is_merged, _merged_into = (
            _is_branch_merged(wt_path, repo_path, is_linked)
            if (live_branch and not _is_branch_protected_gc(repo_path, live_branch, delivery_cfg))
            else (False, None)
        )

        if not is_settled and not is_merged:
            _maybe_repair_binding()
            continue

        reason = f"settled:{settled_status}" if is_settled else "merged"
        slug = _slug(str(primary_ref or wt_path.name))
        bucket, entry = _reclaim_worktree(
            sr,
            wt_path,
            repo_path,
            live_branch,
            is_linked,
            slug=slug,
            allow_dirty_save=is_settled,
            apply=apply,
            trasher=trasher,
            reason=reason,
            pass_name="bound",
            affected_repos=affected_repos,
            work_item_ref=primary_ref,
            delivery_cfg=delivery_cfg,
        )
        if bucket == "reclaimed":
            handled_paths.add(wt_res)
            reclaimed.append(entry)
            planned_removed.add(wt_res)
        elif entry.get("skip_reason") == "dirty_unsettled":
            _maybe_repair_binding()
            deferred_dirty_unsettled[wt_res] = entry
        else:
            _maybe_repair_binding()
            handled_paths.add(wt_res)
            skipped.append(entry)

    # Pre-compute and deduplicate root candidates and group dirs before Pass 2 mutations.
    precomputed_ages: dict[str, float] = {}
    root_scans: list[tuple[list[Path], list[Path]]] = [
        _discover_root_candidates(root) for root in discovered_roots
    ]
    all_candidates: list[tuple[Path, str]] = []
    seen_candidates: set[str] = set()
    for cands, _groups in root_scans:
        for cand in cands:
            if cand.is_symlink():
                continue
            try:
                cand_res = str(cand.resolve())
            except OSError:
                continue
            if cand_res in seen_candidates or _is_protected_root(cand, discovered_roots, main_repo_roots):
                continue
            seen_candidates.add(cand_res)
            all_candidates.append((cand, cand_res))

    all_group_dirs: list[tuple[Path, str]] = []
    seen_group_dirs: set[str] = set()
    for _cands, groups in root_scans:
        for gd in groups:
            if gd.is_symlink():
                continue
            try:
                gd_res = str(gd.resolve())
            except OSError:
                continue
            if gd_res in seen_group_dirs or _is_protected_root(gd, discovered_roots, main_repo_roots):
                continue
            seen_group_dirs.add(gd_res)
            all_group_dirs.append((gd, gd_res))

    # Pass 2: Broken `.git` pointers, empty dirs, and >7d build-artifact stripping across discovered roots
    pass2_seen: set[str] = set()
    resolved_pass2: dict[str, tuple[Path | None, bool, str | None]] = {}
    not_main_pass2: set[str] = set()
    for entry_path, entry_res in all_candidates:
        if _check_budget():
            break
        if entry_res in handled_paths or entry_res in pass2_seen:
            continue
        pass2_seen.add(entry_res)
        if _is_main_checkout(entry_path, main_repo_roots, sr=sr, bindings=bindings):
            handled_paths.add(entry_res)
            continue
        not_main_pass2.add(entry_res)
        bound_rec = bindings.get(entry_res) or {}
        if _is_active(
            entry_path,
            None,
            active_paths,
            active_branches,
            extra_branches=(bound_rec.get("branch"),),
            issue_refs=_binding_refs(bound_rec),
            active_issue_refs=active_issue_refs,
        ):
            handled_paths.add(entry_res)
            skipped.append({"path": entry_res, "skip_reason": "active", "pass": "root_scan"})
            continue

        if _is_empty_worktree_dir(entry_path):
            handled_paths.add(entry_res)
            if apply:
                ok_tr, tr_err = _trash_path(entry_path, trasher=trasher)
                if not ok_tr:
                    skipped.append({"path": entry_res, "skip_reason": tr_err or "trash_failed", "pass": "empty"})
                    continue
                if entry_res in bindings:
                    worktree_bind.unbind_worktree(sr, entry_path)
            empty_removed.append({"path": entry_res, "applied": bool(apply)})
            planned_removed.add(entry_res)
            continue

        broken, broken_reason = _is_broken_gitfile(entry_path)
        if broken:
            handled_paths.add(entry_res)
            if apply:
                _watchman_watch_del(entry_path)
                ok_tr, tr_err = _trash_path(entry_path, trasher=trasher)
                if not ok_tr:
                    skipped.append({"path": entry_res, "skip_reason": tr_err or "trash_failed", "pass": "broken"})
                    continue
                if entry_res in bindings:
                    worktree_bind.unbind_worktree(sr, entry_path)
            broken_removed.append({"path": entry_res, "reason": broken_reason, "applied": bool(apply)})
            planned_removed.add(entry_res)
            continue

        if not os.path.lexists(entry_path / ".git"):
            continue

        repo_path, is_linked, branch = _resolve_repo_for_entry(
            entry_path, bindings, registered_repos, sr=sr, reg_origins=reg_origins
        )
        resolved_pass2[entry_res] = (repo_path, is_linked, branch)
        if _is_active(
            entry_path,
            branch,
            active_paths,
            active_branches,
            extra_branches=(bound_rec.get("branch"),),
            issue_refs=_binding_refs(bound_rec),
            active_issue_refs=active_issue_refs,
        ):
            handled_paths.add(entry_res)
            skipped.append({"path": entry_res, "skip_reason": "active", "pass": "root_scan"})
            continue

        age_s = _idle_age_s(entry_path, ts, fresh_threshold_s=fresh_threshold_s)
        precomputed_ages[entry_res] = age_s
        if eff_artifact_days * 86400.0 < age_s <= eff_stale_days * 86400.0:
            for art_name in sorted(ARTIFACT_DIR_NAMES):
                if _check_budget():
                    break
                art_path = entry_path / art_name
                if art_path.is_symlink() or not art_path.is_dir():
                    continue
                tracked = _git(entry_path, "ls-files", "-z", "--", art_name, timeout=10)
                if tracked is None or tracked.returncode != 0 or tracked.stdout:
                    continue
                if apply:
                    ok_tr, tr_err = _trash_path(art_path, trasher=trasher)
                    if not ok_tr:
                        skipped.append({
                            "path": str(art_path),
                            "worktree": entry_res,
                            "skip_reason": tr_err or "trash_failed",
                            "pass": "artifacts",
                        })
                        continue
                artifacts_stripped.append({
                    "path": str(art_path),
                    "worktree": entry_res,
                    "artifact": art_name,
                    "idle_days": round(age_s / 86400.0, 2),
                    "applied": bool(apply),
                })

    # Pass 3: Stale worktrees (>21d idle) across discovered roots
    pass3_seen: set[str] = set()
    for entry_path, entry_res in all_candidates:
        if _check_budget():
            break
        if entry_res in handled_paths or entry_res in pass3_seen or not os.path.lexists(entry_path):
            continue
        pass3_seen.add(entry_res)
        if entry_res not in not_main_pass2 and _is_main_checkout(entry_path, main_repo_roots, sr=sr, bindings=bindings):
            handled_paths.add(entry_res)
            continue
        git_marker = entry_path / ".git"
        if git_marker.is_symlink() or not git_marker.exists():
            continue

        bound_rec = bindings.get(entry_res) or {}
        if entry_res in resolved_pass2:
            repo_path, is_linked, branch = resolved_pass2[entry_res]
            if repo_path is None and not is_linked and not git_marker.is_symlink() and git_marker.is_dir():
                run_id = bound_rec.get("run_id")
                cand_raw = (
                    (run_parent_by_id.get(run_id) or {}).get(entry_res)
                    if isinstance(run_id, str) and run_id
                    else None
                ) or run_parent_by_clone.get(entry_res)
                repo_path = _valid_parent_repo_path(sr, entry_path, cand_raw, check_git=True)
        else:
            repo_path, is_linked, branch = _resolve_repo_with_runs(
                entry_path, entry_res, bound_rec, bindings, registered_repos,
                run_parent_by_clone, run_parent_by_id, sr=sr, reg_origins=reg_origins,
            )
        if _is_active(
            entry_path,
            branch,
            active_paths,
            active_branches,
            extra_branches=(bound_rec.get("branch"),),
            issue_refs=_binding_refs(bound_rec),
            active_issue_refs=active_issue_refs,
        ):
            handled_paths.add(entry_res)
            skipped.append({"path": entry_res, "skip_reason": "active", "pass": "stale"})
            continue

        age_s = precomputed_ages.get(entry_res)
        if age_s is None:
            age_s = _idle_age_s(entry_path, ts, fresh_threshold_s=fresh_threshold_s)
        if age_s <= eff_stale_days * 86400.0:
            continue

        handled_paths.add(entry_res)
        primary_ref = _binding_primary_ref(bound_rec)
        slug = _slug(str(primary_ref or entry_path.name))
        bucket, entry_out = _reclaim_worktree(
            sr,
            entry_path,
            repo_path,
            branch,
            is_linked,
            slug=slug,
            allow_dirty_save=True,
            apply=apply,
            trasher=trasher,
            reason=f"stale:{round(age_s / 86400.0, 1)}d",
            pass_name="stale",
            affected_repos=affected_repos,
            work_item_ref=primary_ref,
            delivery_cfg=delivery_cfg,
        )
        if bucket == "reclaimed":
            reclaimed.append(entry_out)
            planned_removed.add(entry_res)
        else:
            skipped.append(entry_out)

    # Clean now-empty depth-1 group directories after depth-2 reclamation.
    for group_dir, group_res in all_group_dirs:
        if _check_budget():
            break
        if group_res in handled_paths or group_res in planned_removed:
            continue
        if _is_active(group_dir, None, active_paths, active_branches):
            continue
        if apply:
            if _is_empty_worktree_dir(group_dir):
                ok_tr, tr_err = _trash_path(group_dir, trasher=trasher)
                if ok_tr:
                    empty_removed.append({"path": group_res, "applied": True})
                else:
                    skipped.append({"path": group_res, "skip_reason": tr_err or "trash_failed", "pass": "empty"})
        else:
            if _group_dir_becomes_empty(group_dir, planned_removed):
                empty_removed.append({"path": group_res, "applied": False})

    stripped_worktrees = {a.get("worktree") for a in artifacts_stripped}
    for wt_res, entry in deferred_dirty_unsettled.items():
        if wt_res not in handled_paths and wt_res not in planned_removed and wt_res not in stripped_worktrees:
            skipped.append(entry)

    if apply and affected_repos:
        for repo in sorted(affected_repos):
            _git(repo, "worktree", "prune", timeout=30)

    # Pass 4: Bounded cleanup of orphaned stale temp dirs under $TMPDIR.
    if (tmp_root is not None or roots is None) and not _check_budget():
        prior_actions = (
            len(reclaimed) + len(artifacts_stripped) + len(broken_removed) + len(empty_removed)
        )
        eff_tmp_hours = (
            tmp_stale_hours
            if tmp_stale_hours is not None
            else wgc_cfg.get("tmp_stale_hours", DEFAULT_TMP_STALE_HOURS)
        )
        tmp_res = cleanup_stale_tmp_dirs(
            tmp_root=tmp_root,
            stale_hours=eff_tmp_hours,
            now=ts,
            dry_run=not apply,
            active_paths=active_paths,
            main_repo_roots=main_repo_roots,
            trasher=trasher,
            deadline=deadline,
            max_actions=eff_max_actions,
            prior_actions=prior_actions,
        )
        tmp_removed.extend(tmp_res["removed"])
        skipped.extend(tmp_res["skipped"])
        if tmp_res.get("stop_reason") and stop_reason is None:
            stop_reason = tmp_res["stop_reason"]

    return {
        "apply": bool(apply),
        "at": _iso(ts),
        "roots": [str(r) for r in discovered_roots],
        "partial": bool(stop_reason is not None),
        **({"stop_reason": stop_reason} if stop_reason is not None else {}),
        "counts": {
            "reclaimed": len(reclaimed),
            "artifacts_stripped": len(artifacts_stripped),
            "broken_removed": len(broken_removed),
            "empty_removed": len(empty_removed),
            "tmp_removed": len(tmp_removed),
            "unbound_stale": len(unbound_stale),
            "bindings_repaired": len(bindings_repaired),
            "skipped": len(skipped),
        },
        "reclaimed": reclaimed,
        "artifacts_stripped": artifacts_stripped,
        "broken_removed": broken_removed,
        "empty_removed": empty_removed,
        "tmp_removed": tmp_removed,
        "unbound_stale": unbound_stale,
        "bindings_repaired": bindings_repaired,
        "skipped": skipped,
    }
