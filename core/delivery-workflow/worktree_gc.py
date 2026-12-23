"""Issue-lifecycle worktree reclamation and periodic worktree garbage collection (D-4ce2ebca).

Standard library only; zero hardcoded tool names.
- Dynamically discovers adapter worktree roots at `adapters/*/worktree/roots.py`.
- Pass 1: Reclaims bound worktrees (`worktree_bindings.json`) whose issue/iteration/intake is
  settled or whose branch is merged into trunk (unforced remove when clean & merged; verified
  private-ref backup before trashing when dirty or unmerged on a settled issue).
- Pass 2: Across discovered/configured roots, trashes broken `.git` pointers, empty directories,
  and top-level build artifacts (`node_modules`, `dist`) in worktrees idle > `artifact_strip_days`.
- Pass 3: Across discovered/configured roots, reclaims worktrees idle > `stale_days` (clean &
  merged removed directly; dirty or unmerged saved to a verified private ref before trashing).
- Active runs (`runs.db`), active non-done `stops` issues, symlinks, and main checkouts are
  strictly protected and never modified.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import branch_sync
import ready_reconcile
import worktree_bind
from core.workflow import autopilot_config, stops as stops_store
from core.workflow.run_store import RunStore, default_db_path

LOOME_ROOT = Path(__file__).resolve().parents[2]
ADAPTERS_ENV = worktree_bind.ADAPTERS_ENV

DEFAULT_INTERVAL_S = 21600  # 6 hours
DEFAULT_ARTIFACT_STRIP_DAYS = 7
DEFAULT_STALE_DAYS = 21
ARTIFACT_DIR_NAMES = frozenset({"node_modules", "dist"})
SAVED_WORKTREE_PREFIX = "refs/loome/saved/worktree/"
SETTLED_WORK_STATUSES = frozenset({"cancelled", "declined", "duplicate", "done", "released", "archived"})
PROTECTED_BRANCHES = frozenset({"main", "master", "develop", "dev", "HEAD"})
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


def _git(cwd: Path | str, *args: str, timeout: int = 30) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
             "-c", "protocol.ext.allow=never", "-C", str(cwd), *args],
            capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
            env=_git_env(), timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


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
            [trash_bin, str(path)],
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
    except autopilot_config.AutopilotConfigError:
        return {}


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
    for b in all_bindings.values():
        r_str = b.get("repo")
        if isinstance(r_str, str) and r_str:
            rp = Path(r_str).expanduser()
            if rp.is_dir():
                known_repos.append(rp)

    main_repo_roots: set[str] = set()
    for r in known_repos:
        try:
            main_repo_roots.add(str(r.resolve()))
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


def _active_state(sr: Path) -> tuple[set[str], set[str]]:
    """Return `(active_paths, active_branches)` from non-closed `runs.db` rows and non-done `stops` issues."""
    active_paths: set[str] = set()
    active_branches: set[str] = set()
    db_path = default_db_path(sr)
    if db_path.is_file():
        try:
            for row in RunStore(db_path, read_only=True).list_runs(limit=100000):
                if row.get("status") in CLOSED_RUN_STATUSES:
                    continue
                if row.get("worktree"):
                    try:
                        active_paths.add(str(Path(row["worktree"]).expanduser().resolve()))
                    except OSError:
                        pass
                if row.get("branch"):
                    active_branches.add(str(row["branch"]))
                ap_repos = ((row.get("start_args") or {}).get("autopilot") or {}).get("repos")
                if isinstance(ap_repos, list):
                    for entry in ap_repos:
                        if not isinstance(entry, dict):
                            continue
                        if entry.get("clone"):
                            try:
                                active_paths.add(str(Path(entry["clone"]).expanduser().resolve()))
                            except OSError:
                                pass
                        if entry.get("branch"):
                            active_branches.add(str(entry["branch"]))
        except Exception:  # noqa: BLE001
            pass
    try:
        for issue in stops_store.load_issues(sr).values():
            if stops_store.is_done(issue) or (issue.get("work") or {}).get("closed"):
                continue
            for sess in issue.get("sessions") or []:
                if sess.get("cwd"):
                    try:
                        active_paths.add(str(Path(sess["cwd"]).expanduser().resolve()))
                    except OSError:
                        pass
                if sess.get("branch"):
                    active_branches.add(str(sess["branch"]))
    except Exception:  # noqa: BLE001
        pass
    return active_paths, active_branches


def _is_active(path: Path, branch: str | None, active_paths: set[str], active_branches: set[str]) -> bool:
    try:
        res = str(path.resolve())
    except OSError:
        return True  # fail closed if path cannot be resolved
    if res in active_paths:
        return True
    if branch and branch in active_branches:
        return True
    return False


def _is_broken_gitfile(wt_path: Path) -> tuple[bool, str | None]:
    """Return `(is_broken, reason)` when `wt_path / '.git'` is a broken gitdir pointer file."""
    git_marker = wt_path / ".git"
    if git_marker.is_symlink():
        return False, None
    if not git_marker.is_file():
        return False, None
    try:
        raw = git_marker.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return True, "gitfile_unreadable"
    if not raw.startswith("gitdir:"):
        return True, "missing_gitdir_prefix"
    target_raw = raw[len("gitdir:"):].strip()
    if not target_raw:
        return True, "empty_gitdir"
    wt_gd = Path(target_raw) if os.path.isabs(target_raw) else (wt_path / target_raw)
    if wt_gd.is_symlink() or not wt_gd.is_dir():
        return True, "missing_gitdir_target"
    if not (wt_gd / "HEAD").is_file():
        return True, "missing_gitdir_head"
    commondir = wt_gd / "commondir"
    if os.path.lexists(commondir):
        if commondir.is_symlink() or not commondir.is_file():
            return True, "invalid_commondir"
        try:
            cd_raw = commondir.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return True, "commondir_unreadable"
        if not cd_raw:
            return True, "empty_commondir"
        cd = Path(cd_raw) if os.path.isabs(cd_raw) else (wt_gd / cd_raw)
        if cd.is_symlink() or not cd.is_dir():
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


def _worktree_newest_mtime(wt_path: Path) -> float:
    """Newest timestamp across HEAD commit and bounded non-artifact file walk (never follows symlinks)."""
    newest = 0.0
    log_p = _git(wt_path, "log", "-1", "--format=%ct", "HEAD", timeout=10)
    if log_p is not None and log_p.returncode == 0:
        val = log_p.stdout.strip()
        if val.isdigit():
            newest = max(newest, float(val))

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


def _idle_age_s(wt_path: Path, now: dt.datetime) -> float:
    newest = _worktree_newest_mtime(wt_path)
    if newest <= 0.0:
        return 0.0
    return max(0.0, now.timestamp() - newest)


def _is_main_checkout(path: Path, main_repo_roots: set[str]) -> bool:
    try:
        res = str(path.resolve())
    except OSError:
        return True
    if res in main_repo_roots:
        return True
    git_marker = path / ".git"
    if git_marker.is_dir() and not git_marker.is_symlink():
        # If other linked worktrees depend on this `.git`, treat it as a main checkout.
        wts = worktree_bind._repo_worktrees(path)
        if len(wts) > 1:
            return True
    return False


def _resolve_repo_for_entry(
    entry_path: Path,
    bindings: dict[str, dict[str, Any]],
    registered_repos: list[Path],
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
    if isinstance(bound.get("repo"), str) and bound["repo"]:
        cand = Path(bound["repo"]).expanduser()
        if cand.is_dir():
            try:
                cand_res = cand.resolve()
                if cand_res != entry_res and (_git(cand_res, "rev-parse", "--git-dir") or subprocess.CompletedProcess([], 1)).returncode == 0:
                    return cand_res, False, branch
            except OSError:
                pass

    origin_p = _git(entry_path, "remote", "get-url", "origin", timeout=10)
    if origin_p is not None and origin_p.returncode == 0 and origin_p.stdout.strip():
        url = origin_p.stdout.strip()
        local_url = url[len("file://"):] if url.startswith("file://") else url
        if "://" not in local_url:
            cand = Path(local_url).expanduser()
            if cand.is_dir():
                try:
                    cand_res = cand.resolve()
                    if cand_res != entry_res and (_git(cand_res, "rev-parse", "--git-dir") or subprocess.CompletedProcess([], 1)).returncode == 0:
                        return cand_res, False, branch
                except OSError:
                    pass
        for reg in registered_repos:
            try:
                reg_res = reg.resolve()
                if reg_res == entry_res:
                    continue
                reg_origin = _git(reg_res, "remote", "get-url", "origin", timeout=10)
                if reg_origin is not None and reg_origin.returncode == 0 and reg_origin.stdout.strip() == url:
                    return reg_res, False, branch
            except OSError:
                continue

    return None, False, branch


def _is_settled_in_db(binding: dict[str, Any], work_index: ready_reconcile._WorkIndex, db: Any) -> tuple[bool, str | None]:
    refs = [binding.get("issue_ref"), binding.get("iteration_ref"), binding.get("intake_ref")]
    for ref in refs:
        if not ref:
            continue
        info = work_index.lookup(str(ref))
        for st in (info.get("intake_status"), info.get("iteration_status")):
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
    branch: str | None,
    is_linked: bool,
) -> tuple[bool, str | None]:
    """True when `wt_path`'s HEAD (and branch if non-protected) is an ancestor of trunk in `repo_path`."""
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


def _save_worktree_to_ref(
    wt_path: Path,
    repo_path: Path | None,
    slug: str,
    *,
    branch: str | None = None,
    is_linked: bool = False,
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
        if hd_p is not None and hd_p.returncode == 0 and hd_p.stdout.strip():
            head_sha = hd_p.stdout.strip()
            merged, _ = _is_branch_merged(wt_path, repo_path, branch, True)
            if not merged and not ready_reconcile._commit_reachable_in_repo(
                repo_path, head_sha, exclude_branch=branch
            ):
                ref = _save_linked_head_ref(repo_path, slug, head_sha)
                if not ref:
                    return {"ok": False, "reason": "save_ref_failed"}
                return {"ok": True, "state": "saved", "ref": ref, "commit": head_sha, "files": 0}

    return {"ok": True, "state": "nothing"}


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
    issue_ref: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Reclaim one non-active, non-main worktree safely. Returns `(bucket, entry)`."""
    base_entry: dict[str, Any] = {
        "path": str(wt_path),
        "repo": str(repo_path) if repo_path else None,
        "branch": branch,
        "reason": reason,
        "pass": pass_name,
    }
    if issue_ref:
        base_entry["issue_ref"] = issue_ref

    is_dirty, dirty_files = ready_reconcile._worktree_dirty(wt_path)
    is_merged, merged_into = _is_branch_merged(wt_path, repo_path, branch, is_linked)
    is_clean_merged = (not is_dirty) and is_merged

    if not is_clean_merged and not allow_dirty_save:
        return "skipped", {
            **base_entry,
            "skip_reason": "dirty_unsettled",
            "dirty_files": dirty_files,
        }

    if not apply:
        return "reclaimed", {
            **base_entry,
            "action": "remove" if is_clean_merged else "save_and_trash",
            "applied": False,
        }

    saved_ref: str | None = None
    if is_clean_merged:
        if is_linked and repo_path is not None:
            rm = _git(repo_path, "worktree", "remove", str(wt_path), timeout=60)
            if rm is None or rm.returncode != 0:
                return "skipped", {
                    **base_entry,
                    "skip_reason": "worktree_remove_failed",
                    "error": (rm.stderr if rm else "git error").strip()[:200],
                }
        else:
            ok_tr, tr_err = _trash_path(wt_path, trasher=trasher)
            if not ok_tr:
                return "skipped", {**base_entry, "skip_reason": tr_err or "trash_failed"}
        branch_deleted = False
        if repo_path is not None and branch and branch not in PROTECTED_BRANCHES:
            still_out = any(w["branch"] == branch for w in worktree_bind._repo_worktrees(repo_path))
            if not still_out:
                branch_deleted = ready_reconcile._delete_branch_safely(
                    repo_path, branch, ancestor_ref=merged_into, force=False
                )
        unbound = worktree_bind.unbind_worktree(sr, wt_path)["unbound"]
        if repo_path is not None:
            affected_repos.add(repo_path)
        return "reclaimed", {
            **base_entry,
            "action": "remove",
            "applied": True,
            "branch_deleted": branch_deleted,
            "unbound": unbound,
        }

    # Dirty or unmerged commits: save to private ref in parent repo first, verify, then trash.
    save_res = _save_worktree_to_ref(wt_path, repo_path, slug, branch=branch, is_linked=is_linked)
    if not save_res.get("ok"):
        return "skipped", {
            **base_entry,
            "skip_reason": save_res.get("reason") or "save_failed",
            **({"error": save_res["error"]} if save_res.get("error") else {}),
        }
    if save_res.get("state") == "saved":
        saved_ref = save_res.get("ref")

    ok_tr, tr_err = _trash_path(wt_path, trasher=trasher)
    if not ok_tr:
        return "skipped", {
            **base_entry,
            "skip_reason": tr_err or "trash_failed",
            **({"saved_ref": saved_ref} if saved_ref else {}),
        }

    if repo_path is not None:
        _git(repo_path, "worktree", "prune", timeout=30)
        affected_repos.add(repo_path)

    branch_deleted = False
    if repo_path is not None and branch and branch not in PROTECTED_BRANCHES:
        still_out = any(w["branch"] == branch for w in worktree_bind._repo_worktrees(repo_path))
        if not still_out:
            if is_merged:
                branch_deleted = ready_reconcile._delete_branch_safely(
                    repo_path, branch, ancestor_ref=merged_into, force=False
                )
            elif saved_ref is not None:
                branch_deleted = ready_reconcile._delete_branch_safely(repo_path, branch, force=True)

    unbound = worktree_bind.unbind_worktree(sr, wt_path)["unbound"]
    return "reclaimed", {
        **base_entry,
        "action": "save_and_trash",
        "applied": True,
        "branch_deleted": branch_deleted,
        "unbound": unbound,
        **({"saved_ref": saved_ref} if saved_ref else {}),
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
) -> dict[str, Any]:
    """Run 3-pass worktree lifecycle reclamation and periodic GC across discovered roots."""
    sr = Path(state_root)
    ts = _utcnow(now)
    cfg = _load_cfg(sr, config)
    wgc_cfg = cfg.get("worktree_gc") if isinstance(cfg.get("worktree_gc"), dict) else {}

    eff_stale_days = float(
        stale_days if stale_days is not None else wgc_cfg.get("stale_days", DEFAULT_STALE_DAYS)
    )
    eff_artifact_days = float(
        artifact_strip_days
        if artifact_strip_days is not None
        else wgc_cfg.get("artifact_strip_days", DEFAULT_ARTIFACT_STRIP_DAYS)
    )

    bindings = worktree_bind.load_bindings(sr)
    discovered_roots, main_repo_roots, registered_repos = discover_roots(
        sr,
        roots=roots,
        config=cfg,
        adapters_root=adapters_root,
        home=home,
        bindings=bindings,
    )
    active_paths, active_branches = _active_state(sr)
    work_index = ready_reconcile._WorkIndex(db)

    reclaimed: list[dict[str, Any]] = []
    artifacts_stripped: list[dict[str, Any]] = []
    broken_removed: list[dict[str, Any]] = []
    empty_removed: list[dict[str, Any]] = []
    unbound_stale: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    handled_paths: set[str] = set()
    affected_repos: set[Path] = set()

    # Pass 1: Settled / merged bound worktrees (`worktree_bindings.json`)
    for bound_key, binding in sorted(bindings.items()):
        wt_path = Path(binding.get("path") or bound_key)
        if wt_path.is_symlink():
            skipped.append({"path": str(wt_path), "skip_reason": "symlink", "pass": "bound"})
            continue

        if not os.path.lexists(wt_path):
            if apply:
                worktree_bind.unbind_worktree(sr, wt_path)
            unbound_stale.append({
                "path": str(wt_path),
                "issue_ref": binding.get("issue_ref"),
                "reason": "missing_path",
                "applied": bool(apply),
            })
            continue

        if not wt_path.is_dir():
            skipped.append({"path": str(wt_path), "skip_reason": "not_directory", "pass": "bound"})
            continue

        wt_res = str(wt_path.resolve())
        if _is_main_checkout(wt_path, main_repo_roots):
            handled_paths.add(wt_res)
            skipped.append({"path": wt_res, "skip_reason": "main_checkout", "pass": "bound"})
            continue

        broken, _broken_reason = _is_broken_gitfile(wt_path)
        if broken:
            # Let Pass 2 handle broken pointers if under a discovered root (or unbind if missing).
            continue

        repo_path, is_linked, live_branch = _resolve_repo_for_entry(wt_path, bindings, registered_repos)
        branch = live_branch or binding.get("branch")

        if _is_active(wt_path, branch, active_paths, active_branches):
            handled_paths.add(wt_res)
            skipped.append({"path": wt_res, "skip_reason": "active", "pass": "bound"})
            continue

        is_settled, settled_status = _is_settled_in_db(binding, work_index, db)
        is_merged, _merged_into = (
            _is_branch_merged(wt_path, repo_path, branch, is_linked)
            if (branch and branch not in PROTECTED_BRANCHES)
            else (False, None)
        )

        if not is_settled and not is_merged:
            continue

        handled_paths.add(wt_res)
        reason = f"settled:{settled_status}" if is_settled else "merged"
        slug = _slug(str(binding.get("issue_ref") or wt_path.name))
        bucket, entry = _reclaim_worktree(
            sr,
            wt_path,
            repo_path,
            branch,
            is_linked,
            slug=slug,
            allow_dirty_save=is_settled,
            apply=apply,
            trasher=trasher,
            reason=reason,
            pass_name="bound",
            affected_repos=affected_repos,
            issue_ref=binding.get("issue_ref"),
        )
        if bucket == "reclaimed":
            reclaimed.append(entry)
        else:
            skipped.append(entry)

    # Pre-compute idle ages before Pass 2 mutations so trashing artifacts does not alter parent mtime.
    precomputed_ages: dict[str, float] = {}

    # Pass 2: Broken `.git` pointers, empty dirs, and >7d build-artifact stripping across discovered roots
    for root in discovered_roots:
        try:
            children = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            continue
        for entry in children:
            if entry.name.startswith("."):
                continue
            entry_path = Path(entry.path)
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            try:
                entry_res = str(entry_path.resolve())
            except OSError:
                continue
            if entry_res in handled_paths:
                continue
            if _is_main_checkout(entry_path, main_repo_roots):
                handled_paths.add(entry_res)
                continue
            if entry_res in active_paths:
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
                continue

            broken, broken_reason = _is_broken_gitfile(entry_path)
            if broken:
                handled_paths.add(entry_res)
                if apply:
                    ok_tr, tr_err = _trash_path(entry_path, trasher=trasher)
                    if not ok_tr:
                        skipped.append({"path": entry_res, "skip_reason": tr_err or "trash_failed", "pass": "broken"})
                        continue
                    if entry_res in bindings:
                        worktree_bind.unbind_worktree(sr, entry_path)
                broken_removed.append({"path": entry_res, "reason": broken_reason, "applied": bool(apply)})
                continue

            if not os.path.lexists(entry_path / ".git"):
                continue

            repo_path, is_linked, branch = _resolve_repo_for_entry(entry_path, bindings, registered_repos)
            if _is_active(entry_path, branch, active_paths, active_branches):
                handled_paths.add(entry_res)
                skipped.append({"path": entry_res, "skip_reason": "active", "pass": "root_scan"})
                continue

            age_s = _idle_age_s(entry_path, ts)
            precomputed_ages[entry_res] = age_s
            if age_s > eff_artifact_days * 86400.0:
                for art_name in sorted(ARTIFACT_DIR_NAMES):
                    art_path = entry_path / art_name
                    if art_path.is_symlink() or not art_path.is_dir():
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
    for root in discovered_roots:
        try:
            children = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            continue
        for entry in children:
            if entry.name.startswith("."):
                continue
            entry_path = Path(entry.path)
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            try:
                entry_res = str(entry_path.resolve())
            except OSError:
                continue
            if entry_res in handled_paths or not os.path.lexists(entry_path):
                continue
            if _is_main_checkout(entry_path, main_repo_roots):
                continue
            git_marker = entry_path / ".git"
            if git_marker.is_symlink() or not git_marker.exists():
                continue

            repo_path, is_linked, branch = _resolve_repo_for_entry(entry_path, bindings, registered_repos)
            if _is_active(entry_path, branch, active_paths, active_branches):
                skipped.append({"path": entry_res, "skip_reason": "active", "pass": "stale"})
                continue

            age_s = precomputed_ages.get(entry_res)
            if age_s is None:
                age_s = _idle_age_s(entry_path, ts)
            if age_s <= eff_stale_days * 86400.0:
                continue

            bound_rec = bindings.get(entry_res) or {}
            slug = _slug(str(bound_rec.get("issue_ref") or entry_path.name))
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
                issue_ref=bound_rec.get("issue_ref"),
            )
            if bucket == "reclaimed":
                reclaimed.append(entry_out)
            else:
                skipped.append(entry_out)

    if apply and affected_repos:
        for repo in sorted(affected_repos):
            _git(repo, "worktree", "prune", timeout=30)

    return {
        "apply": bool(apply),
        "at": _iso(ts),
        "roots": [str(r) for r in discovered_roots],
        "counts": {
            "reclaimed": len(reclaimed),
            "artifacts_stripped": len(artifacts_stripped),
            "broken_removed": len(broken_removed),
            "empty_removed": len(empty_removed),
            "unbound_stale": len(unbound_stale),
            "skipped": len(skipped),
        },
        "reclaimed": reclaimed,
        "artifacts_stripped": artifacts_stripped,
        "broken_removed": broken_removed,
        "empty_removed": empty_removed,
        "unbound_stale": unbound_stale,
        "skipped": skipped,
    }
