"""Reconcile and auto-archive settled `ready` runs (D-588fd77d).

Standard library only; no tool names and no natural-language heuristics.
Every classification uses pure git facts and store states:
- `ghost`: worktree does not exist AND local branch does not exist (and no open HITL).
- `merged`: local branch tip is an ancestor of default/remote main (`git merge-base --is-ancestor`)
  OR patch-equivalent (`git cherry` has zero `+` commits on a shared history).
- `cancelled`: linked intake or iteration has a settled/closed status (`cancelled`, `declined`,
  `duplicate`, `done`, `released`, `archived`) AND no open HITL item remains.
- `undecided`: local branch still exists with unmerged unique commits and active/open work (or
  cannot be safely settled yet); kept in `ready` with rich structured decision context.

Safe archival (`apply=True`):
- Never force-removes dirty worktrees (preserves them and skips archival for that run).
- Saves a private ref backup (`refs/loome/saved/ready/<slug(run_id)>`) before deleting any
  branch whose commits are not yet in `HEAD` (including patch-equivalent and cancelled branches).
- Removes clean non-main worktrees safely (unforced) and deletes merged/cancelled branches.
- Transitions settled runs in `runs.db` from `ready` -> `done` with `archive_reason` metadata.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from core.handoff import hitl
from core.workflow.run_store import RunStore, default_db_path

SAVED_READY_PREFIX = "refs/loome/saved/ready/"
SETTLED_WORK_STATUSES = frozenset({"cancelled", "declined", "duplicate", "done", "released", "archived"})
ACTIVE_ITER_STATUSES = frozenset({"ready", "in_progress", "verifying"})
CLOSED_ITER_STATUSES = frozenset({"done", "released", "cancelled"})
COMPLETED_ITER_STATUSES = frozenset({"done", "released"})
CLOSED_TASK_STATUSES = frozenset({"done", "released", "cancelled", "completed", "closed"})
OPEN_RUN_STATUSES = ("queued", "running", "waiting", "interrupted", "manual", "ready")
SKIP_SYNC_ARCHIVE_REASONS = frozenset({"cancelled", "ghost"})
PROTECTED_BRANCHES = frozenset({"main", "master", "develop", "dev", "HEAD"})
DEFAULT_INTERVAL_S = 3600
MAX_RUNS = 100000
MAX_SUBJECTS = 20
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


class ReconcileError(Exception):
    def __init__(self, message: str, code: str = "state", **extra: Any):
        super().__init__(message)
        self.code = code
        self.extra = extra or {}


def _utcnow(now: dt.datetime | None = None) -> dt.datetime:
    return (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.") or "run"


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k.startswith("GIT_CONFIG")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    return env


def _git(cwd: Path | str, *args: str, gitdir: Path | None = None, timeout: int = 30) -> subprocess.CompletedProcess | None:
    where = [f"--git-dir={gitdir}"] if gitdir else ["-C", str(cwd)]
    try:
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
             "-c", "protocol.ext.allow=never", *where, *args],
            capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
            env=_git_env(), timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _sa(row: dict) -> dict:
    sa = row.get("start_args")
    return dict(sa) if isinstance(sa, dict) else {}


def _ap(sa: dict) -> dict:
    ap = sa.get("autopilot")
    sa["autopilot"] = dict(ap) if isinstance(ap, dict) else {}
    return sa["autopilot"]


def _is_autopilot_clone(sr: Path, path: str | None) -> bool:
    if not path:
        return False
    root = (Path(sr) / "autopilot" / "worktrees").resolve()
    try:
        p = Path(path).resolve()
    except OSError:
        return False
    return p != root and root in p.parents


def _repo_from_worktree(wt: Path) -> Path | None:
    proc = _git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if proc is None or proc.returncode != 0 or not proc.stdout.strip():
        return None
    common = Path(proc.stdout.strip()).resolve()
    return common.parent if common.name == ".git" else common


def _is_standalone_clone(wt: Path) -> bool:
    """True when `wt` has its own `.git` directory rather than a linked worktree gitfile."""
    gd = wt / ".git"
    return gd.is_dir() and not gd.is_symlink()


def _resolve_repo_for_run(
    row: dict,
    ap: dict,
    resolve_repo: Callable[[str], Path | None] | None = None,
) -> Path | None:
    wt = row.get("worktree")
    wt_p = Path(wt).expanduser() if isinstance(wt, str) and wt else None
    wt_res = wt_p.resolve() if wt_p is not None and wt_p.is_dir() else None
    wt_standalone = wt_res is not None and _is_standalone_clone(wt_res)

    def _usable(cand: Path) -> Path | None:
        if not cand.is_dir():
            return None
        if (_git(cand, "rev-parse", "--git-dir") or _failed()).returncode != 0:
            return None
        res = cand.resolve()
        if wt_standalone and res == wt_res:
            return None
        return res

    for candidate in (ap.get("repo"),):
        if isinstance(candidate, str) and candidate:
            found = _usable(Path(candidate).expanduser())
            if found is not None:
                return found
    if wt_res is not None and not wt_standalone:
        found = _repo_from_worktree(wt_res)
        if found is not None:
            return found
    item = ap.get("item") if isinstance(ap.get("item"), dict) else {}
    repos = item.get("repos") or []
    if resolve_repo is not None and repos:
        try:
            p = resolve_repo(repos[0])
            if p is not None:
                found = _usable(Path(p))
                if found is not None:
                    return found
        except Exception:  # noqa: BLE001
            pass
    return None


def _failed() -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 1, "", "")


def _default_refs(repo: Path) -> list[str]:
    """Candidate default branch refs in priority order (remote default first, then local default)."""
    refs: list[str] = []
    sym = _git(repo, "symbolic-ref", "-q", "refs/remotes/origin/HEAD")
    if sym is not None and sym.returncode == 0 and sym.stdout.strip():
        target = sym.stdout.strip()
        if (_git(repo, "rev-parse", "--verify", "-q", f"{target}^{{commit}}") or _failed()).returncode == 0:
            refs.append(target)
            if target.startswith("refs/remotes/origin/"):
                short = target[len("refs/remotes/origin/"):]
                local = f"refs/heads/{short}"
                if (_git(repo, "rev-parse", "--verify", "-q", f"{local}^{{commit}}") or _failed()).returncode == 0:
                    refs.append(local)
    for cand in ("refs/remotes/origin/main", "refs/remotes/origin/master", "refs/heads/main", "refs/heads/master"):
        if cand not in refs and (_git(repo, "rev-parse", "--verify", "-q", f"{cand}^{{commit}}") or _failed()).returncode == 0:
            refs.append(cand)
    return refs


def _worktrees(repo: Path) -> list[dict[str, Any]]:
    proc = _git(repo, "worktree", "list", "--porcelain", "-z")
    if proc is None or proc.returncode != 0:
        return []
    out: list[dict[str, Any]] = []
    for block in proc.stdout.split("\0\0"):
        fields = dict((f.split(" ", 1) + [""])[:2] for f in block.split("\0") if f)
        if "worktree" in fields:
            br = fields.get("branch", "")
            out.append({
                "path": fields["worktree"],
                "resolved": str(Path(fields["worktree"]).resolve()),
                "main": not out,
                "branch": br[len("refs/heads/"):] if br.startswith("refs/heads/") else None,
                "locked": "locked" in fields,
            })
    return out


def _worktree_dirty(wt: Path) -> tuple[bool, list[str]]:
    """Return (is_dirty, dirty_files). Unreadable worktrees count as dirty so nothing is lost."""
    proc = _git(wt, "status", "--porcelain", "--untracked-files=normal")
    if proc is None or proc.returncode != 0:
        return True, ["<unreadable>"]
    files = [line for line in proc.stdout.splitlines() if line.strip()]
    gd = _git(wt, "rev-parse", "--absolute-git-dir")
    if gd is None or gd.returncode != 0 or not gd.stdout.strip():
        files.append("<gitdir_unreadable>")
        return True, files
    own = Path(gd.stdout.strip())
    for marker in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG"):
        if (own / marker).exists():
            files.append(f"<in_progress:{marker}>")
    return bool(files), files


def _is_zero_commit_branch(
    branch_sha: str | None,
    recorded_base: Any,
    observed_git: dict | None = None,
) -> bool:
    """True when a branch has zero commits past its immutable recorded base commit SHA.

    Checks the immutable hex commit SHA first so a stale `observed_git.commits_ahead == 0`
    never overrides a confirmed commit beyond `recorded_base`.
    """
    if branch_sha and isinstance(recorded_base, str):
        base_str = recorded_base.strip()
        if _COMMIT_SHA_RE.fullmatch(base_str):
            tip_low = branch_sha.strip().lower()
            base_low = base_str.lower()
            return tip_low == base_low or tip_low.startswith(base_low) or base_low.startswith(tip_low)
    if isinstance(observed_git, dict):
        ahead = observed_git.get("commits_ahead")
        if not isinstance(ahead, bool) and ahead == 0:
            return True
    return False


def _check_merged(repo: Path, branch_sha: str, target_refs: list[str]) -> tuple[bool, str | None, str | None]:
    """Return (is_merged, merge_reason, merged_into_ref)."""
    for ref in target_refs:
        anc = _git(repo, "merge-base", "--is-ancestor", branch_sha, ref)
        if anc is not None and anc.returncode == 0:
            return True, "ancestor", ref
    for ref in target_refs:
        # Ensure they share history before trusting `git cherry`.
        mb = _git(repo, "merge-base", ref, branch_sha)
        if mb is None or mb.returncode != 0 or not mb.stdout.strip():
            continue
        cherry = _git(repo, "cherry", ref, branch_sha)
        if cherry is None or cherry.returncode != 0:
            continue
        lines = [ln.strip() for ln in cherry.stdout.splitlines() if ln.strip()]
        if lines and all(ln.startswith("- ") for ln in lines):
            return True, "patch_equivalent", ref
    return False, None, None


class _WorkIndex:
    """Read-only lookup of intake and iteration records from `data.Data` (or a callable)."""

    def __init__(self, db: Any = None):
        self.intakes: dict[str, dict] = {}
        self.iterations: dict[str, dict] = {}
        self._lookup_fn: Callable[[str], dict | None] | None = db if callable(db) else None
        if db is None or self._lookup_fn is not None:
            return
        for kind, bucket in (("intake", self.intakes), ("iteration", self.iterations)):
            try:
                rows = db.q(kind=kind, limit=0) or []
            except Exception:  # noqa: BLE001
                rows = []
            for rec in rows:
                if not isinstance(rec, dict):
                    continue
                for key in (rec.get("id"), rec.get("alias"), rec.get("number"), rec.get("full_number")):
                    if key:
                        bucket[str(key)] = rec

    def lookup(self, intake_ref: str | None) -> dict[str, Any]:
        empty = {"intake_ref": intake_ref, "intake_status": None, "iteration_ref": None, "iteration_status": None}
        if not intake_ref:
            return empty
        if self._lookup_fn is not None:
            try:
                got = self._lookup_fn(str(intake_ref))
                if isinstance(got, dict):
                    return {**empty, **got}
            except Exception:  # noqa: BLE001
                return empty
            return empty
        rec = self.intakes.get(str(intake_ref))
        if rec is None:
            it_rec = self.iterations.get(str(intake_ref))
            if it_rec is not None:
                data = it_rec.get("data") or {}
                iref = it_rec.get("number") or it_rec.get("alias") or it_rec.get("id")
                return {
                    "intake_ref": str(intake_ref),
                    "intake_status": None,
                    "iteration_ref": str(iref) if iref else None,
                    "iteration_status": data.get("status"),
                }
            return empty
        data = rec.get("data") or {}
        display_ref = rec.get("number") or rec.get("alias") or rec.get("id")
        intake_status = data.get("status") or data.get("state")
        iter_ref = None
        iter_status = None
        for wi in data.get("work_items") or []:
            key = wi.get("id") or wi.get("ref") if isinstance(wi, dict) else wi
            if not key:
                continue
            it = self.iterations.get(str(key))
            if it is not None:
                idata = it.get("data") or {}
                iter_ref = str(it.get("number") or it.get("alias") or it.get("id"))
                iter_status = idata.get("status")
                break
        return {
            "intake_ref": str(display_ref) if display_ref else str(intake_ref),
            "intake_status": str(intake_status) if intake_status else None,
            "iteration_ref": iter_ref,
            "iteration_status": str(iter_status) if iter_status else None,
        }


def _load_hitl_items(sr: Path) -> list[dict]:
    """Load all HITL items after strict symlink/integrity checks. Fails closed on errors."""
    hdir = hitl.hitl_dir(sr)
    ipath = hitl.items_path(sr)
    try:
        hst = os.lstat(hdir)
    except FileNotFoundError:
        hst = None
    except OSError as exc:
        raise ReconcileError(f"cannot inspect HITL directory {hdir}: {exc}") from exc
    if hst is not None:
        if stat.S_ISLNK(hst.st_mode) or not stat.S_ISDIR(hst.st_mode):
            raise ReconcileError(f"invalid HITL directory {hdir}")
        try:
            ist = os.lstat(ipath)
        except FileNotFoundError:
            ist = None
        except OSError as exc:
            raise ReconcileError(f"cannot inspect HITL store {ipath}: {exc}") from exc
        if ist is not None:
            if stat.S_ISLNK(ist.st_mode) or not stat.S_ISREG(ist.st_mode):
                raise ReconcileError(f"invalid HITL store file {ipath}")
            try:
                with ipath.open("r", encoding="utf-8") as fh:
                    for lineno, raw in enumerate(fh, 1):
                        line = raw.strip()
                        if not line:
                            continue
                        ev = json.loads(line)
                        if not isinstance(ev, dict) or not isinstance(ev.get("id"), str) or not isinstance(ev.get("set"), dict):
                            raise ReconcileError(f"corrupt HITL event at {ipath}:{lineno}")
            except ReconcileError:
                raise
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise ReconcileError(f"cannot read HITL store {ipath}: {exc}") from exc
    try:
        return hitl.list_items(sr, status=None)
    except Exception as exc:  # noqa: BLE001 - fail closed so open HITL items are never bypassed
        raise ReconcileError(f"cannot load HITL items: {type(exc).__name__}: {exc}") from exc


def _hitl_index(sr: Path) -> tuple[dict[str, list[dict]], dict[str, set[str]]]:
    """Return `(by_run, open_by_record)` for non-notice HITL items."""
    by_run: dict[str, list[dict]] = {}
    open_by_record: dict[str, set[str]] = {}
    for item in _load_hitl_items(sr):
        if hitl.is_notice(item):
            continue
        origin = item.get("origin") or {}
        rid = origin.get("run_id")
        if rid:
            by_run.setdefault(str(rid), []).append(item)
        if item.get("status") == "open" and origin.get("kind") == "record":
            rkind = origin.get("record_kind")
            if isinstance(rkind, str) and rkind:
                for key in ("ref", "issue"):
                    val = origin.get(key)
                    if isinstance(val, str) and val:
                        open_by_record.setdefault(rkind, set()).add(val)
    return by_run, open_by_record


def _hitl_by_run(sr: Path) -> dict[str, list[dict]]:
    """Load HITL items grouped by `origin.run_id`. Fails closed on any unreadable or corrupt HITL store."""
    by_run, _ = _hitl_index(sr)
    return by_run


def _decision_context(
    repo: Path | None,
    branch: str | None,
    branch_sha: str | None,
    base_ref: str | None,
    work_info: dict[str, Any],
    hitl_status: str,
    hitl_ids: list[str],
    wt_exists: bool,
    branch_exists: bool,
    dirty_files: list[str],
) -> dict[str, Any]:
    commits_ahead: int | None = None
    commits_behind: int | None = None
    shortstat = ""
    subjects: list[str] = []
    if repo is not None and branch_sha and base_ref:
        lr = _git(repo, "rev-list", "--left-right", "--count", f"{base_ref}...{branch_sha}")
        if lr is not None and lr.returncode == 0:
            parts = lr.stdout.strip().split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                commits_behind, commits_ahead = int(parts[0]), int(parts[1])
        st = _git(repo, "diff", "--shortstat", f"{base_ref}...{branch_sha}")
        if st is not None and st.returncode == 0:
            shortstat = st.stdout.strip()
        lg = _git(repo, "log", f"--max-count={MAX_SUBJECTS}", "--format=%s", f"{base_ref}..{branch_sha}")
        if lg is not None and lg.returncode == 0:
            subjects = [ln for ln in lg.stdout.splitlines() if ln.strip()]
    elif repo is not None and branch_sha:
        lg = _git(repo, "log", f"--max-count={MAX_SUBJECTS}", "--format=%s", branch_sha)
        if lg is not None and lg.returncode == 0:
            subjects = [ln for ln in lg.stdout.splitlines() if ln.strip()]
    return {
        "commits_ahead": commits_ahead,
        "commits_behind": commits_behind,
        "base_ref": base_ref,
        "shortstat": shortstat,
        "commit_subjects": subjects,
        "intake_ref": work_info.get("intake_ref"),
        "intake_status": work_info.get("intake_status"),
        "iteration_ref": work_info.get("iteration_ref"),
        "iteration_status": work_info.get("iteration_status"),
        "hitl_status": hitl_status,
        "hitl_ids": hitl_ids,
        "dirty_files": dirty_files,
        "worktree_exists": wt_exists,
        "branch_exists": branch_exists,
        "repo": str(repo) if repo is not None else None,
        "branch": branch,
    }


def _commit_reachable_in_repo(repo: Path, sha: str, *, exclude_branch: str | None = None) -> bool:
    """True when `sha` exists in `repo` and is reachable from a surviving ref (other than `exclude_branch`)."""
    chk = _git(repo, "cat-file", "-e", f"{sha}^{{commit}}")
    if chk is None or chk.returncode != 0:
        return False
    refs = _git(repo, "for-each-ref", "--contains", sha, "--format=%(refname)")
    if refs is None or refs.returncode != 0:
        return False
    excluded = f"refs/heads/{exclude_branch}" if exclude_branch else None
    return any(ln.strip() and ln.strip() != excluded for ln in refs.stdout.splitlines())


def _save_clone_head_backup(repo: Path, clone: Path, run_id: str, clone_head: str) -> str:
    """Fetch `clone`'s HEAD into a private ref in distinct surviving `repo` and verify it."""
    if repo.resolve() == clone.resolve():
        raise ReconcileError("cannot save standalone clone backup into itself")
    gd = clone / ".git"
    if gd.is_symlink() or not gd.is_dir():
        raise ReconcileError("standalone clone .git is not a plain directory")
    for here, dirs, files in os.walk(gd):
        for name in (*dirs, *files):
            if os.path.islink(os.path.join(here, name)):
                raise ReconcileError(f"refusing symlink inside clone .git: {name}")
    base = SAVED_READY_PREFIX + _slug(run_id)
    for n in range(1, 20):
        ref = base if n == 1 else f"{base}-{n}"
        existing = _git(repo, "rev-parse", "--verify", "-q", ref)
        if existing is not None and existing.returncode == 0:
            if existing.stdout.strip() == clone_head:
                return ref
            continue
        fetched = _git(
            repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
            "--no-recurse-submodules", str(clone), f"HEAD:{ref}",
            timeout=120,
        )
        verify = _git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
        if fetched is not None and fetched.returncode == 0 and verify is not None and verify.stdout.strip() == clone_head:
            return ref
        raise ReconcileError(
            f"failed to fetch clone HEAD into {ref}: {(fetched.stderr if fetched else '').strip()[:200]}"
        )
    raise ReconcileError(f"could not find unused backup ref under {base}")


def _save_ready_backup(repo: Path, run_id: str, sha: str) -> str:
    base = SAVED_READY_PREFIX + _slug(run_id)
    for n in range(1, 20):
        ref = base if n == 1 else f"{base}-{n}"
        existing = _git(repo, "rev-parse", "--verify", "-q", ref)
        if existing is not None and existing.returncode == 0:
            if existing.stdout.strip() == sha:
                return ref
            continue
        made = _git(repo, "update-ref", ref, sha, "0" * 40)
        verify = _git(repo, "rev-parse", "--verify", "-q", ref)
        if made is not None and made.returncode == 0 and verify is not None and verify.stdout.strip() == sha:
            return ref
        raise ReconcileError(f"failed to save backup ref {ref}: {(made.stderr if made else '').strip()[:200]}")
    raise ReconcileError(f"could not find unused backup ref under {base}")


def _delete_branch_safely(repo: Path, branch: str, *, ancestor_ref: str | None = None, force: bool = False) -> bool:
    if branch in PROTECTED_BRANCHES:
        return False
    if force:
        proc = _git(repo, "branch", "-D", branch)
        return proc is not None and proc.returncode == 0
    if ancestor_ref:
        # Use a throwaway gitdir whose HEAD is `ancestor_ref` so `git branch -d` verifies containment
        # without touching any real checkout.
        common_p = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        target_p = _git(repo, "rev-parse", "--verify", f"{ancestor_ref}^{{commit}}")
        if common_p and common_p.returncode == 0 and target_p and target_p.returncode == 0:
            tmp = Path(tempfile.mkdtemp(prefix="loome-ready-branch-"))
            try:
                (tmp / "commondir").write_text(f"{common_p.stdout.strip()}\n", encoding="utf-8")
                (tmp / "HEAD").write_text(f"{target_p.stdout.strip()}\n", encoding="utf-8")
                proc = _git(repo, "branch", "-d", branch, gitdir=tmp)
                return proc is not None and proc.returncode == 0
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
    proc = _git(repo, "branch", "-d", branch)
    return proc is not None and proc.returncode == 0


def _pending_messages(sr: Path, run_id: str) -> int | None:
    """Count queued inbox messages for `run_id`. Returns None (fail closed) on unreadable/symlinked inbox."""
    inbox_root = Path(sr) / "autopilot" / "inbox"
    inbox = inbox_root / hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:20]
    for check in (inbox_root, inbox):
        try:
            st = os.lstat(check)
        except FileNotFoundError:
            return 0
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return None
    try:
        count = 0
        with os.scandir(inbox) as it:
            for entry in it:
                if entry.name.endswith(".msg"):
                    if entry.is_symlink():
                        return None
                    if entry.is_file(follow_symlinks=False):
                        count += 1
        return count
    except OSError:
        return None


def _inspect_repo_entry(
    entry: dict,
    row_branch: str | None,
    resolve_repo: Callable[[str], Path | None] | None,
    observed_entry: dict | None = None,
) -> dict[str, Any]:
    name = entry.get("name")
    clone_str = entry.get("clone")
    clone_path = Path(clone_str).expanduser() if isinstance(clone_str, str) and clone_str else None
    clone_exists = bool(clone_path and clone_path.is_dir())
    clone_res = clone_path.resolve() if clone_exists else None
    clone_standalone = bool(clone_exists and clone_path is not None and _is_standalone_clone(clone_path))
    branch = entry.get("branch") or row_branch

    def _usable(cand: Path) -> Path | None:
        if not cand.is_dir():
            return None
        if (_git(cand, "rev-parse", "--git-dir") or _failed()).returncode != 0:
            return None
        res = cand.resolve()
        if clone_res is not None and clone_standalone and res == clone_res:
            return None
        return res

    repo: Path | None = None
    if isinstance(entry.get("repo"), str) and entry["repo"]:
        repo = _usable(Path(entry["repo"]).expanduser())
    if repo is None and clone_res is not None and not clone_standalone:
        found = _repo_from_worktree(clone_res)
        if found is not None:
            repo = _usable(found)
    if repo is None and resolve_repo is not None and isinstance(name, str) and name:
        try:
            cand = resolve_repo(name)
            if cand is not None:
                repo = _usable(Path(cand))
        except Exception:  # noqa: BLE001
            pass

    branch_sha: str | None = None
    branch_exists = False
    branch_absent = False
    if repo is not None and branch:
        bp = _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}")
        if bp is not None and bp.returncode == 0 and bp.stdout.strip():
            branch_exists = True
            branch_sha = bp.stdout.strip()
        elif bp is not None and bp.returncode == 1:
            branch_absent = True

    is_dirty = False
    dirty_files: list[str] = []
    if clone_exists and clone_path is not None:
        is_dirty, dirty_files = _worktree_dirty(clone_path)

    target_refs = _default_refs(repo) if repo is not None else []
    base_ref = target_refs[0] if target_refs else entry.get("base")
    is_merged = False
    merge_reason: str | None = None
    merged_into: str | None = None
    if repo is not None and branch_exists and branch_sha and target_refs:
        if not _is_zero_commit_branch(branch_sha, entry.get("base"), observed_entry):
            is_merged, merge_reason, merged_into = _check_merged(repo, branch_sha, target_refs)

    clone_unmerged = False
    if clone_exists and clone_path is not None and branch_absent and repo is not None:
        if not target_refs:
            clone_unmerged = True
        else:
            ch = _git(clone_path, "rev-parse", "--verify", "-q", "HEAD^{commit}")
            if ch is None or ch.returncode != 0 or not ch.stdout.strip():
                clone_unmerged = True
            else:
                c_merged, _, _ = _check_merged(repo, ch.stdout.strip(), target_refs)
                if not c_merged:
                    clone_unmerged = True

    return {
        "name": name or (repo.name if repo is not None else None),
        "repo": repo,
        "clone_path": clone_path,
        "clone_exists": clone_exists,
        "clone_standalone": clone_standalone,
        "branch": branch,
        "branch_sha": branch_sha,
        "branch_exists": branch_exists,
        "branch_absent": branch_absent,
        "is_dirty": is_dirty,
        "dirty_files": dirty_files,
        "target_refs": target_refs,
        "base_ref": base_ref,
        "is_merged": is_merged,
        "merge_reason": merge_reason,
        "merged_into": merged_into,
        "clone_unmerged": clone_unmerged,
    }


def _inspect_run(
    sr: Path,
    row: dict,
    work_index: _WorkIndex,
    hitl_map: dict[str, list[dict]],
    resolve_repo: Callable[[str], Path | None] | None,
) -> dict[str, Any]:
    run_id = row["run_id"]
    sa = _sa(row)
    ap = _ap(sa)
    branch = row.get("branch")
    wt_str = row.get("worktree")
    wt_path = Path(wt_str).expanduser() if isinstance(wt_str, str) and wt_str else None
    wt_exists = bool(wt_path and wt_path.is_dir())

    work_info = work_index.lookup(row.get("intake_ref"))
    run_hitl = hitl_map.get(run_id, [])
    open_hitl = [i for i in run_hitl if i.get("status") == "open"]
    hitl_status = "open" if open_hitl else ("closed" if run_hitl else "none")
    hitl_ids = [i["id"] for i in open_hitl] if open_hitl else [i["id"] for i in run_hitl]
    pending_msgs = _pending_messages(sr, run_id)
    work_settled = (
        work_info.get("intake_status") in SETTLED_WORK_STATUSES
        or work_info.get("iteration_status") in SETTLED_WORK_STATUSES
    )
    open_non_h4 = [i for i in open_hitl if i.get("gate") != "H4"]

    raw_repos = ap.get("repos")
    obs_git = ap.get("observed_git") if isinstance(ap.get("observed_git"), dict) else None
    obs_repos = obs_git.get("repos") if obs_git and isinstance(obs_git.get("repos"), list) else []
    dict_repos = [e for e in raw_repos if isinstance(e, dict)] if isinstance(raw_repos, list) else []
    if dict_repos:
        if not obs_repos and obs_git and len(dict_repos) == 1:
            obs_repos = [obs_git]
        repo_infos = [
            _inspect_repo_entry(
                e,
                branch,
                resolve_repo,
                obs_repos[i] if i < len(obs_repos) and isinstance(obs_repos[i], dict) else None,
            )
            for i, e in enumerate(dict_repos)
        ]
        all_repos_resolved = bool(repo_infos) and all(ri["repo"] is not None for ri in repo_infos)
        all_branches_absent = all_repos_resolved and all(ri["branch_absent"] for ri in repo_infos)
        existing_branches = [ri for ri in repo_infos if ri["branch_exists"]]
        all_existing_merged = (
            all_repos_resolved
            and all(ri["branch_exists"] or ri["branch_absent"] for ri in repo_infos)
            and bool(existing_branches)
            and all(ri["is_merged"] for ri in existing_branches)
            and not any(ri["clone_unmerged"] for ri in repo_infos)
        )
        is_dirty = any(ri["is_dirty"] for ri in repo_infos)
        dirty_files = [f"{ri['name'] or ri['repo']}: {f}" for ri in repo_infos for f in ri["dirty_files"]]
        primary = next((ri for ri in repo_infos if ri["branch_exists"]), repo_infos[0])
        is_self_applied = bool(ap.get("applied"))
        merge_reason_out = primary["merge_reason"]
        merged_into_out = primary["merged_into"]
        if pending_msgs is None or pending_msgs > 0:
            classification = "undecided"
        elif is_self_applied and all_repos_resolved and all_branches_absent and not wt_exists:
            classification = "merged" if not open_non_h4 else "undecided"
            merge_reason_out = merge_reason_out or "self_apply"
            merged_into_out = merged_into_out or str(ap.get("applied"))
        elif all_repos_resolved and all_branches_absent and not wt_exists:
            classification = "ghost" if not open_hitl else "undecided"
        elif all_existing_merged:
            classification = "merged" if not open_non_h4 else "undecided"
        elif work_settled and not open_hitl:
            classification = "cancelled"
        else:
            classification = "undecided"
        return {
            "run_id": run_id,
            "row": row,
            "sa": sa,
            "ap": ap,
            "multi": True,
            "plain_directory": False,
            "repo_infos": repo_infos,
            "all_repos_resolved": all_repos_resolved,
            "repo": primary["repo"],
            "branch": branch,
            "branch_sha": primary["branch_sha"],
            "branch_exists": bool(existing_branches),
            "wt_path": wt_path,
            "wt_exists": wt_exists,
            "wt_is_main": False,
            "wt_is_linked": False,
            "wt_is_standalone": False,
            "is_dirty": is_dirty,
            "dirty_files": dirty_files,
            "target_refs": primary["target_refs"],
            "base_ref": primary["base_ref"],
            "merge_reason": merge_reason_out if classification == "merged" else None,
            "merged_into": merged_into_out if classification == "merged" else None,
            "work_info": work_info,
            "hitl_status": hitl_status,
            "hitl_ids": hitl_ids,
            "open_hitl": open_hitl,
            "pending_messages": pending_msgs,
            "classification": classification,
        }

    if not branch and sa.get("plain_directory") and raw_repos == []:
        if pending_msgs is None or pending_msgs > 0:
            classification = "undecided"
        elif not wt_exists:
            classification = "ghost" if not open_hitl else "undecided"
        elif work_settled and not open_hitl:
            classification = "cancelled"
        else:
            classification = "undecided"
        return {
            "run_id": run_id,
            "row": row,
            "sa": sa,
            "ap": ap,
            "multi": False,
            "plain_directory": True,
            "repo_infos": [],
            "all_repos_resolved": True,
            "repo": None,
            "branch": None,
            "branch_sha": None,
            "branch_exists": False,
            "wt_path": wt_path,
            "wt_exists": wt_exists,
            "wt_is_main": False,
            "wt_is_linked": False,
            "wt_is_standalone": False,
            "is_dirty": False,
            "dirty_files": [],
            "target_refs": [],
            "base_ref": None,
            "merge_reason": None,
            "merged_into": None,
            "work_info": work_info,
            "hitl_status": hitl_status,
            "hitl_ids": hitl_ids,
            "open_hitl": open_hitl,
            "pending_messages": pending_msgs,
            "classification": classification,
        }

    repo = _resolve_repo_for_run(row, ap, resolve_repo)
    branch_sha: str | None = None
    branch_exists = False
    branch_absent = False
    if repo is not None and branch:
        bp = _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}")
        if bp is not None and bp.returncode == 0 and bp.stdout.strip():
            branch_exists = True
            branch_sha = bp.stdout.strip()
        elif bp is not None and bp.returncode == 1:
            branch_absent = True

    wt_is_main = False
    wt_is_linked = False
    wt_is_standalone = bool(wt_exists and wt_path is not None and _is_standalone_clone(wt_path))
    is_dirty = False
    dirty_files = []
    if wt_exists and wt_path is not None:
        is_dirty, dirty_files = _worktree_dirty(wt_path)
        if repo is not None:
            wt_resolved = str(wt_path.resolve())
            for info in _worktrees(repo):
                if info["resolved"] == wt_resolved:
                    wt_is_main = bool(info["main"])
                    wt_is_linked = not wt_is_main
                    break

    target_refs = _default_refs(repo) if repo is not None else []
    base_ref = target_refs[0] if target_refs else ap.get("base")

    is_merged = False
    merge_reason = None
    merged_into = None
    if repo is not None and branch_exists and branch_sha and target_refs:
        if not _is_zero_commit_branch(branch_sha, ap.get("base"), obs_git):
            is_merged, merge_reason, merged_into = _check_merged(repo, branch_sha, target_refs)

    is_self_applied = bool(ap.get("applied"))
    if pending_msgs is None or pending_msgs > 0:
        classification = "undecided"
    elif is_self_applied and branch_absent and not wt_exists:
        classification = "merged" if not open_non_h4 else "undecided"
        merge_reason = merge_reason or "self_apply"
        merged_into = merged_into or str(ap.get("applied"))
    elif repo is not None and branch_absent and not wt_exists:
        classification = "ghost" if not open_hitl else "undecided"
    elif branch_exists and is_merged:
        classification = "merged" if not open_non_h4 else "undecided"
    elif work_settled and not open_hitl:
        classification = "cancelled"
    else:
        classification = "undecided"

    return {
        "run_id": run_id,
        "row": row,
        "sa": sa,
        "ap": ap,
        "multi": False,
        "plain_directory": False,
        "repo_infos": [],
        "all_repos_resolved": repo is not None,
        "repo": repo,
        "branch": branch,
        "branch_sha": branch_sha,
        "branch_exists": branch_exists,
        "wt_path": wt_path,
        "wt_exists": wt_exists,
        "wt_is_main": wt_is_main,
        "wt_is_linked": wt_is_linked,
        "wt_is_standalone": wt_is_standalone,
        "is_dirty": is_dirty,
        "dirty_files": dirty_files,
        "target_refs": target_refs,
        "base_ref": base_ref,
        "merge_reason": merge_reason if classification == "merged" else None,
        "merged_into": merged_into if classification == "merged" else None,
        "work_info": work_info,
        "hitl_status": hitl_status,
        "hitl_ids": hitl_ids,
        "open_hitl": open_hitl,
        "pending_messages": pending_msgs,
        "classification": classification,
    }


def _apply_multi(sr: Path, store: RunStore, info: dict[str, Any], now: dt.datetime,
                 base_entry: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    run_id = info["run_id"]
    cls = info["classification"]
    wt_path: Path | None = info["wt_path"]
    repo_infos: list[dict[str, Any]] = info["repo_infos"]

    if info["wt_exists"] and info["is_dirty"]:
        return "skipped", {
            **base_entry,
            "reason": "dirty_worktree",
            "dirty_files": info["dirty_files"],
            "worktree_preserved": True,
        }

    if info["wt_exists"] and not info["all_repos_resolved"]:
        return "skipped", {**base_entry, "reason": "no_distinct_repo", "worktree_preserved": True}

    if any(ri["clone_exists"] and (ri["repo"] is None or ri["repo"].resolve() == ri["clone_path"].resolve())
           for ri in repo_infos):
        return "skipped", {**base_entry, "reason": "no_distinct_repo", "worktree_preserved": True}

    saved_repos: list[dict[str, Any]] = []
    for ri in repo_infos:
        ri["saved_ref"] = None
        if ri["repo"] is not None and ri["branch_exists"] and ri["branch_sha"]:
            head_anc = _git(ri["repo"], "merge-base", "--is-ancestor", ri["branch_sha"], "HEAD")
            in_head = head_anc is not None and head_anc.returncode == 0
            need_backup = (not in_head) or (cls == "cancelled") or (ri["merge_reason"] == "patch_equivalent")
            if need_backup:
                try:
                    ri["saved_ref"] = _save_ready_backup(ri["repo"], run_id, ri["branch_sha"])
                    saved_repos.append({"name": ri["name"], "repo": str(ri["repo"]), "ref": ri["saved_ref"]})
                except ReconcileError as exc:
                    return "skipped", {**base_entry, "reason": "backup_failed", "error": str(exc)}

    worktree_removed = False
    if info["wt_exists"] and wt_path is not None and _is_autopilot_clone(sr, str(wt_path)):
        for ri in repo_infos:
            if not ri["clone_exists"]:
                continue
            clone_p: Path = ri["clone_path"]
            r_repo: Path = ri["repo"]
            if not ri["clone_standalone"]:
                return "skipped", {
                    **base_entry,
                    "reason": "clone_unreadable",
                    "worktree_preserved": True,
                }
            hp = _git(clone_p, "rev-parse", "--verify", "-q", "HEAD^{commit}")
            if hp is None or hp.returncode != 0 or not hp.stdout.strip():
                return "skipped", {
                    **base_entry,
                    "reason": "clone_head_unreadable",
                    "worktree_preserved": True,
                }
            clone_head = hp.stdout.strip()
            if not _commit_reachable_in_repo(r_repo, clone_head, exclude_branch=ri["branch"]):
                try:
                    clone_saved = _save_clone_head_backup(r_repo, clone_p, run_id, clone_head)
                except ReconcileError as exc:
                    return "skipped", {
                        **base_entry,
                        "reason": "clone_backup_failed",
                        "error": str(exc),
                        "worktree_preserved": True,
                    }
                if not _commit_reachable_in_repo(r_repo, clone_head, exclude_branch=ri["branch"]):
                    return "skipped", {
                        **base_entry,
                        "reason": "clone_backup_unverified",
                        "worktree_preserved": True,
                    }
                if ri["saved_ref"] is None:
                    ri["saved_ref"] = clone_saved
                    saved_repos.append({"name": ri["name"], "repo": str(r_repo), "ref": clone_saved})
                elif clone_saved != ri["saved_ref"]:
                    saved_repos.append({"name": ri["name"], "repo": str(r_repo), "ref": clone_saved})
        shutil.rmtree(wt_path, ignore_errors=True)
        if wt_path.exists():
            return "skipped", {**base_entry, "reason": "worktree_remove_failed"}
        worktree_removed = True

    deleted_count = 0
    for ri in repo_infos:
        r_repo = ri["repo"]
        br = ri["branch"]
        if r_repo is not None and ri["branch_exists"] and br and br not in PROTECTED_BRANCHES:
            still_checked_out = any(w["branch"] == br for w in _worktrees(r_repo))
            if not still_checked_out:
                if cls == "merged" and ri["merge_reason"] == "ancestor":
                    if _delete_branch_safely(r_repo, br, ancestor_ref=ri["merged_into"], force=False):
                        deleted_count += 1
                elif ri["saved_ref"] is not None:
                    if _delete_branch_safely(r_repo, br, force=True):
                        deleted_count += 1
    branch_deleted = deleted_count > 0

    sa = info["sa"]
    ap = _ap(sa)
    ap["archive_reason"] = cls
    ap["archived_at"] = _iso(now)
    if info["merge_reason"]:
        ap["merge_reason"] = info["merge_reason"]
    if saved_repos:
        ap["saved_ref"] = saved_repos[0]["ref"]
        ap["saved_repos"] = saved_repos
    if worktree_removed:
        ap["cleaned"] = True

    transitioned = store.transition(run_id, ["ready"], "done", start_args=sa)
    if not transitioned:
        return "skipped", {**base_entry, "reason": "status_changed"}

    closed_hitl: list[str] = []
    for item in info["open_hitl"]:
        if item.get("gate") == "H4":
            try:
                hitl.close_item(sr, item["id"], reason=f"ready_archived:{cls}", by="ready_reconcile")
                closed_hitl.append(item["id"])
            except Exception:  # noqa: BLE001
                pass

    return "archived", {
        **base_entry,
        "status": "done",
        "archive_reason": cls,
        "worktree_removed": worktree_removed,
        "branch_deleted": branch_deleted,
        **({"saved_ref": saved_repos[0]["ref"], "saved_repos": saved_repos} if saved_repos else {}),
        **({"closed_hitl": closed_hitl} if closed_hitl else {}),
    }


def _apply_one(sr: Path, store: RunStore, info: dict[str, Any], now: dt.datetime) -> tuple[str, dict[str, Any]]:
    """Archive a single settled run safely. Returns (bucket, summary_entry)."""
    run_id = info["run_id"]
    cls = info["classification"]
    repo: Path | None = info["repo"]
    branch: str | None = info["branch"]
    branch_sha: str | None = info["branch_sha"]
    wt_path: Path | None = info["wt_path"]

    base_entry: dict[str, Any] = {
        "run_id": run_id,
        "classification": cls,
        "branch": branch,
        "worktree": str(wt_path) if wt_path else None,
        "repo": str(repo) if repo else None,
        "intake_ref": info["work_info"].get("intake_ref"),
        "iteration_ref": info["work_info"].get("iteration_ref"),
    }
    if info["merge_reason"]:
        base_entry["merge_reason"] = info["merge_reason"]
        base_entry["merged_into"] = info["merged_into"]

    if info.get("multi"):
        return _apply_multi(sr, store, info, now, base_entry)

    # Never force-remove a dirty worktree or delete its checked-out branch.
    if info["wt_exists"] and not info["wt_is_main"] and info["is_dirty"]:
        return "skipped", {
            **base_entry,
            "reason": "dirty_worktree",
            "dirty_files": info["dirty_files"],
            "worktree_preserved": True,
        }

    # Before saving a backup or removing any non-main worktree/clone, require a distinct surviving repo.
    if info["wt_exists"] and wt_path is not None and not info["wt_is_main"]:
        if repo is None or repo.resolve() == wt_path.resolve():
            return "skipped", {
                **base_entry,
                "reason": "no_distinct_repo",
                "worktree_preserved": True,
            }

    saved_ref: str | None = None
    if repo is not None and info["branch_exists"] and branch_sha:
        head_anc = _git(repo, "merge-base", "--is-ancestor", branch_sha, "HEAD")
        in_head = head_anc is not None and head_anc.returncode == 0
        need_backup = (not in_head) or (cls == "cancelled") or (info["merge_reason"] == "patch_equivalent")
        if need_backup:
            try:
                saved_ref = _save_ready_backup(repo, run_id, branch_sha)
            except ReconcileError as exc:
                return "skipped", {**base_entry, "reason": "backup_failed", "error": str(exc)}

    worktree_removed = False
    clone_saved_ref: str | None = None
    if info["wt_exists"] and wt_path is not None and not info["wt_is_main"]:
        if info["wt_is_linked"] and repo is not None:
            rm = _git(repo, "worktree", "remove", str(wt_path))
            if rm is None or rm.returncode != 0:
                return "skipped", {
                    **base_entry,
                    "reason": "worktree_remove_failed",
                    "error": (rm.stderr if rm else "git error").strip()[:200],
                    **({"saved_ref": saved_ref} if saved_ref else {}),
                }
            worktree_removed = True
        elif _is_autopilot_clone(sr, str(wt_path)):
            if not info["wt_is_standalone"]:
                return "skipped", {
                    **base_entry,
                    "reason": "clone_unreadable",
                    "worktree_preserved": True,
                    **({"saved_ref": saved_ref} if saved_ref else {}),
                }
            hp = _git(wt_path, "rev-parse", "--verify", "-q", "HEAD^{commit}")
            if hp is None or hp.returncode != 0 or not hp.stdout.strip():
                return "skipped", {
                    **base_entry,
                    "reason": "clone_head_unreadable",
                    "worktree_preserved": True,
                    **({"saved_ref": saved_ref} if saved_ref else {}),
                }
            clone_head = hp.stdout.strip()
            if not _commit_reachable_in_repo(repo, clone_head, exclude_branch=branch):
                try:
                    clone_saved = _save_clone_head_backup(repo, wt_path, run_id, clone_head)
                except ReconcileError as exc:
                    return "skipped", {
                        **base_entry,
                        "reason": "clone_backup_failed",
                        "error": str(exc),
                        "worktree_preserved": True,
                        **({"saved_ref": saved_ref} if saved_ref else {}),
                    }
                if not _commit_reachable_in_repo(repo, clone_head, exclude_branch=branch):
                    return "skipped", {
                        **base_entry,
                        "reason": "clone_backup_unverified",
                        "worktree_preserved": True,
                        **({"saved_ref": saved_ref or clone_saved} if (saved_ref or clone_saved) else {}),
                    }
                if saved_ref is None:
                    saved_ref = clone_saved
                elif clone_saved != saved_ref:
                    clone_saved_ref = clone_saved
            shutil.rmtree(wt_path, ignore_errors=True)
            if wt_path.exists():
                return "skipped", {
                    **base_entry,
                    "reason": "worktree_remove_failed",
                    **({"saved_ref": saved_ref} if saved_ref else {}),
                }
            worktree_removed = True

    branch_deleted = False
    if repo is not None and info["branch_exists"] and branch and branch not in PROTECTED_BRANCHES:
        still_checked_out = any(w["branch"] == branch for w in _worktrees(repo))
        if not still_checked_out:
            if cls == "merged" and info["merge_reason"] == "ancestor":
                branch_deleted = _delete_branch_safely(repo, branch, ancestor_ref=info["merged_into"], force=False)
            elif saved_ref is not None:
                branch_deleted = _delete_branch_safely(repo, branch, force=True)

    sa = info["sa"]
    ap = _ap(sa)
    ap["archive_reason"] = cls
    ap["archived_at"] = _iso(now)
    if info["merge_reason"]:
        ap["merge_reason"] = info["merge_reason"]
    if saved_ref:
        ap["saved_ref"] = saved_ref
    if clone_saved_ref:
        ap["clone_saved_ref"] = clone_saved_ref
    if worktree_removed:
        ap["cleaned"] = True

    transitioned = store.transition(run_id, ["ready"], "done", start_args=sa)
    if not transitioned:
        return "skipped", {**base_entry, "reason": "status_changed"}

    closed_hitl: list[str] = []
    for item in info["open_hitl"]:
        if item.get("gate") == "H4":
            try:
                hitl.close_item(sr, item["id"], reason=f"ready_archived:{cls}", by="ready_reconcile")
                closed_hitl.append(item["id"])
            except Exception:  # noqa: BLE001
                pass

    return "archived", {
        **base_entry,
        "status": "done",
        "archive_reason": cls,
        "worktree_removed": worktree_removed,
        "branch_deleted": branch_deleted,
        **({"saved_ref": saved_ref} if saved_ref else {}),
        **({"clone_saved_ref": clone_saved_ref} if clone_saved_ref else {}),
        **({"closed_hitl": closed_hitl} if closed_hitl else {}),
    }


def _record_keys(rec: dict) -> list[str]:
    return [str(rec[k]) for k in ("id", "alias", "number", "full_number") if rec.get(k)]


def _linked_iter_ids(intake_rec: dict, iter_by_key: dict[str, dict]) -> tuple[list[str], list[str]]:
    """Resolve linked iteration record IDs and unresolved refs from `work_items` and `led_to`."""
    data = intake_rec.get("data") or {}
    raw_refs: list[str] = []
    for wi in data.get("work_items") or []:
        key = wi.get("id") or wi.get("ref") if isinstance(wi, dict) else wi
        if key:
            raw_refs.append(str(key))
    links_out = (intake_rec.get("links") or {}).get("out") or []
    for edge in links_out:
        if isinstance(edge, dict) and edge.get("rel") == "led_to" and edge.get("dst"):
            raw_refs.append(str(edge["dst"]))
    resolved: list[str] = []
    unresolved: list[str] = []
    for ref in raw_refs:
        it = iter_by_key.get(ref)
        if it is not None:
            if it["id"] not in resolved:
                resolved.append(it["id"])
        elif ref not in unresolved:
            unresolved.append(ref)
    return resolved, unresolved


def _is_eligible_done_run(row: dict) -> bool:
    if row.get("task_type") in ("repro", "research", "review"):
        return False
    ap = _ap(_sa(row))
    if ap.get("repro") or ap.get("prep"):
        return False
    if row.get("error_code") == "nothing_to_do":
        return False
    reason = ap.get("archive_reason")
    if reason in SKIP_SYNC_ARCHIVE_REASONS and not (reason == "ghost" and ap.get("applied")):
        return False
    return bool(row.get("intake_ref"))


def _enrich_links(db: Any, recs: list[dict], warnings: list[str]) -> list[dict] | None:
    """Hydrate `links` on `db.q()` records via `db.get_many` (folds `link_events.removes`).

    Returns `None` (fail closed) if `db.get_many` raises or omits/errors any requested record ID.
    """
    if not recs or not hasattr(db, "get_many"):
        return recs
    ids = [str(r["id"]) for r in recs if r.get("id")]
    if not ids:
        return recs
    try:
        full = db.get_many(ids)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"sync_completed_work get_many failed: {type(exc).__name__}: {exc}")
        return None
    if not isinstance(full, list):
        warnings.append("sync_completed_work get_many returned non-list payload; failing closed")
        return None
    by_id: dict[str, dict] = {}
    for item in full:
        if isinstance(item, dict) and item.get("id") and "error" not in item:
            by_id[str(item["id"])] = item
    missing = [rid for rid in ids if rid not in by_id]
    if missing:
        warnings.append(f"sync_completed_work get_many missing/errored record(s): {', '.join(missing[:5])}; failing closed")
        return None
    return [by_id[str(r["id"])] if r.get("id") else r for r in recs]


def sync_completed_work(
    state_root: Path | str,
    *,
    store: RunStore | None = None,
    db: Any = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Auto-sync linked iterations and intakes to `done` when all implement work is settled.

    Only considers background implement runs (never `repro` or `prep`). Skips any iteration
    or intake that still has open/unmerged runs, open non-notice HITL items (run-origin or
    record-origin), open tasks, or active sibling intakes sharing the iteration.
    """
    out: dict[str, Any] = {"iterations": [], "intakes": [], "warnings": []}
    if db is None or callable(db) or not hasattr(db, "q") or not hasattr(db, "update"):
        return out
    sr = Path(state_root)
    if store is None:
        db_path = default_db_path(sr)
        if not db_path.is_file():
            return out
        store = RunStore(db_path, read_only=True)

    # Fast path 1: inspect runs.db before touching the data store or HITL store.
    done_rows = [
        row for row in store.list_runs(status="done", kind="background", limit=MAX_RUNS)
        if _is_eligible_done_run(row)
    ]
    if not done_rows:
        return out

    # Fast path 2: query only `linked` intakes; exit before loading iterations/tasks/links/HITL
    # when no `linked` intake matches any eligible `done` implement run.
    try:
        raw_linked = [r for r in (db.q(kind="intake", status="linked", limit=0) or []) if isinstance(r, dict)]
    except Exception as exc:  # noqa: BLE001
        out["warnings"].append(f"sync_completed_work intake query failed: {type(exc).__name__}: {exc}")
        return out
    linked_recs = [
        r for r in raw_linked
        if str((r.get("data") or {}).get("status") or (r.get("data") or {}).get("state") or "").lower() == "linked"
    ]
    if not linked_recs:
        return out

    done_refs = {str(row["intake_ref"]) for row in done_rows}
    if not any(any(k in done_refs for k in _record_keys(rec)) for rec in linked_recs):
        return out

    ts_iso = _iso(_utcnow(now))
    try:
        hitl_by_run, open_hitl_by_record = _hitl_index(sr)
    except ReconcileError as exc:
        out["warnings"].append(str(exc))
        return out

    linked_recs = _enrich_links(db, linked_recs, out["warnings"])
    if linked_recs is None:
        return out
    try:
        iter_recs = [r for r in (db.q(kind="iteration", limit=0) or []) if isinstance(r, dict)]
        task_recs = [r for r in (db.q(kind="task", limit=0) or []) if isinstance(r, dict)]
    except Exception as exc:  # noqa: BLE001
        out["warnings"].append(f"sync_completed_work query failed: {type(exc).__name__}: {exc}")
        return out

    intake_by_key: dict[str, dict] = {}
    intake_by_id: dict[str, dict] = {}
    for rec in linked_recs:
        if rec.get("id"):
            intake_by_id[rec["id"]] = rec
        for k in _record_keys(rec):
            intake_by_key[k] = rec

    iter_by_key: dict[str, dict] = {}
    iter_by_id: dict[str, dict] = {}
    for rec in iter_recs:
        if rec.get("id"):
            iter_by_id[rec["id"]] = rec
        for k in _record_keys(rec):
            iter_by_key[k] = rec

    iter_with_open_tasks: set[str] = set()
    for trec in task_recs:
        tdata = trec.get("data") or {}
        tst = str(tdata.get("status") or "draft").lower()
        if tst in CLOSED_TASK_STATUSES:
            continue
        parent = tdata.get("parent")
        if parent:
            it_rec = iter_by_key.get(str(parent))
            if it_rec is not None:
                iter_with_open_tasks.add(it_rec["id"])

    open_issue_hitl_refs = open_hitl_by_record.get("issue", set())
    open_intake_ids: set[str] = set()
    open_intake_hitl_refs = open_hitl_by_record.get("intake", set()) | open_issue_hitl_refs
    if open_intake_hitl_refs:
        for rec in linked_recs:
            if any(k in open_intake_hitl_refs for k in _record_keys(rec)):
                open_intake_ids.add(rec["id"])

    open_iter_ids_hitl: set[str] = set()
    open_iter_hitl_refs = open_hitl_by_record.get("iteration", set()) | open_issue_hitl_refs
    if open_iter_hitl_refs:
        for it_rec in iter_recs:
            if any(k in open_iter_hitl_refs for k in _record_keys(it_rec)):
                open_iter_ids_hitl.add(it_rec["id"])

    open_iter_ids: set[str] = set()
    for st in OPEN_RUN_STATUSES:
        for row in store.list_runs(status=st, kind="background", limit=MAX_RUNS):
            sa = _sa(row)
            ap = _ap(sa)
            if ap.get("repro") or ap.get("prep"):
                continue
            iref = row.get("intake_ref")
            if iref:
                iref_str = str(iref)
                rec = intake_by_key.get(iref_str)
                if rec is not None:
                    open_intake_ids.add(rec["id"])
                it_direct = iter_by_key.get(iref_str)
                if it_direct is not None:
                    open_iter_ids.add(it_direct["id"])
            binding = sa.get("binding") if isinstance(sa.get("binding"), dict) else {}
            for b_key in ("intake_ref", "issue_ref"):
                b_in = binding.get(b_key)
                if b_in:
                    rec = intake_by_key.get(str(b_in))
                    if rec is not None:
                        open_intake_ids.add(rec["id"])
            for b_key in ("iteration_ref", "issue_ref"):
                b_ref = binding.get(b_key)
                if b_ref:
                    it_bound = iter_by_key.get(str(b_ref))
                    if it_bound is not None:
                        open_iter_ids.add(it_bound["id"])

    eligible_intake_ids: set[str] = set()
    eligible_iter_ids: set[str] = set()
    eligible_iter_by_intake: dict[str, set[str]] = {}
    for row in done_rows:
        sa = _sa(row)
        binding = sa.get("binding") if isinstance(sa.get("binding"), dict) else {}
        iref = row.get("intake_ref")
        rec = intake_by_key.get(str(iref)) if iref else None
        if rec is None:
            continue
        if any(item.get("status") == "open" for item in hitl_by_run.get(row["run_id"], [])):
            open_intake_ids.add(rec["id"])
            continue
        eligible_intake_ids.add(rec["id"])
        bound_iters: set[str] = set()
        for ref_val in (iref, binding.get("iteration_ref"), binding.get("issue_ref")):
            if ref_val:
                it_match = iter_by_key.get(str(ref_val))
                if it_match is not None:
                    bound_iters.add(it_match["id"])
        if bound_iters:
            eligible_iter_ids.update(bound_iters)
            eligible_iter_by_intake.setdefault(rec["id"], set()).update(bound_iters)

    if not eligible_intake_ids:
        return out

    intake_iters_map: dict[str, list[str]] = {}
    unresolved_iters_map: dict[str, list[str]] = {}
    iter_intakes_map: dict[str, set[str]] = {}
    for rec in linked_recs:
        iid = rec.get("id")
        if not iid:
            continue
        it_ids, unresolved = _linked_iter_ids(rec, iter_by_key)
        intake_iters_map[iid] = it_ids
        if unresolved:
            unresolved_iters_map[iid] = unresolved
        for it_id in it_ids:
            iter_intakes_map.setdefault(it_id, set()).add(iid)

    def _iter_status(it_id: str) -> str:
        rec_it = iter_by_id.get(it_id)
        return str((rec_it.get("data") or {}).get("status") or "").lower() if rec_it is not None else ""

    def _is_attributed(iid: str, it_id: str) -> bool:
        if it_id in eligible_iter_by_intake.get(iid, set()):
            return True
        if unresolved_iters_map.get(iid):
            return False
        non_cancelled = [i for i in intake_iters_map.get(iid, ()) if _iter_status(i) != "cancelled"]
        return len(non_cancelled) == 1 and non_cancelled[0] == it_id

    candidate_iter_ids: set[str] = set()
    for iid in eligible_intake_ids:
        for it_id in intake_iters_map.get(iid, ()):
            if it_id in eligible_iter_ids or _is_attributed(iid, it_id):
                candidate_iter_ids.add(it_id)

    candidate_it_recs: list[dict] = []
    for it_id in sorted(candidate_iter_ids):
        it_rec = iter_by_id.get(it_id)
        if it_rec is None:
            continue
        idata = it_rec.get("data") or {}
        ist = str(idata.get("status") or "").lower()
        if ist not in ACTIVE_ITER_STATUSES:
            continue
        if idata.get("verifying_stage") == "awaiting_release":
            continue
        if it_id in iter_with_open_tasks or it_id in open_iter_ids_hitl or it_id in open_iter_ids:
            continue
        linked_intakes = iter_intakes_map.get(it_id, set())
        blocked = False
        for iid in linked_intakes:
            lrec = intake_by_id.get(iid)
            if lrec is None:
                continue
            lst = str((lrec.get("data") or {}).get("status") or (lrec.get("data") or {}).get("state") or "").lower()
            if lst in SETTLED_WORK_STATUSES:
                continue
            if iid in open_intake_ids or iid not in eligible_intake_ids or not _is_attributed(iid, it_id):
                blocked = True
                break
        if blocked:
            continue
        candidate_it_recs.append(it_rec)

    pre_release_map: dict[str, dict] = {}
    if candidate_it_recs and hasattr(db, "get_many"):
        try:
            import intake as intake_mod

            collected = intake_mod.collect_pre_release_for_iterations(db, candidate_it_recs)
        except Exception as exc:  # noqa: BLE001 - fail closed when blockers cannot be checked
            out["warnings"].append(
                f"sync_completed_work pre-release check failed: {type(exc).__name__}: {exc}; failing closed"
            )
            return out
        if not isinstance(collected, dict):
            out["warnings"].append("sync_completed_work pre-release check returned non-dict; failing closed")
            return out
        pre_release_map = collected

    for it_rec in candidate_it_recs:
        it_id = it_rec["id"]
        if hasattr(db, "get_many"):
            entry = pre_release_map.get(it_id)
            if not isinstance(entry, dict) or not isinstance(entry.get("open_hard"), list):
                out["warnings"].append(
                    f"sync_completed_work missing pre-release entry for {it_rec.get('alias') or it_id}; skipping"
                )
                continue
            if entry["open_hard"]:
                continue
        idata = it_rec.get("data") or {}
        try:
            db.update(it_rec["id"], {"status": "done", "done_at": ts_iso}, expect_rev=it_rec.get("rev"))
        except Exception as exc:  # noqa: BLE001
            out["warnings"].append(f"sync iteration {it_rec.get('alias') or it_id} failed: {type(exc).__name__}: {exc}")
            continue
        idata["status"] = "done"
        idata["done_at"] = ts_iso
        out["iterations"].append(it_rec.get("alias") or it_id)

    for iid in sorted(eligible_intake_ids):
        if iid in open_intake_ids:
            continue
        rec = intake_by_id.get(iid)
        if rec is None:
            continue
        data = rec.get("data") or {}
        st = str(data.get("status") or data.get("state") or "").lower()
        if st != "linked":
            continue
        if unresolved_iters_map.get(iid):
            continue
        it_ids = intake_iters_map.get(iid) or []
        if not it_ids:
            continue
        it_statuses = [
            str((iter_by_id[it_id].get("data") or {}).get("status") or "").lower()
            for it_id in it_ids if it_id in iter_by_id
        ]
        if not it_statuses:
            continue
        if not all(s in CLOSED_ITER_STATUSES for s in it_statuses):
            continue
        if not any(s in COMPLETED_ITER_STATUSES for s in it_statuses):
            continue
        history = list(data.get("history") or data.get("intake_history") or [])
        history.append({
            "at": ts_iso,
            "by": "autopilot:sync",
            "state": "done",
            "reason": "linked_work_done",
        })
        patch = {
            "status": "done",
            "updated_at": ts_iso,
            "done_at": ts_iso,
            "history": history,
        }
        try:
            db.update(rec["id"], patch, expect_rev=rec.get("rev"))
        except Exception as exc:  # noqa: BLE001
            out["warnings"].append(f"sync intake {rec.get('alias') or iid} failed: {type(exc).__name__}: {exc}")
            continue
        out["intakes"].append(rec.get("alias") or iid)

    return out


def reconcile(
    state_root: Path | str,
    *,
    db: Any = None,
    apply: bool = False,
    now: dt.datetime | None = None,
    resolve_repo: Callable[[str], Path | None] | None = None,
) -> dict[str, Any]:
    """Scan all `ready` runs, classify deterministically, and optionally archive settled ones."""
    sr = Path(state_root)
    ts = _utcnow(now)
    db_path = default_db_path(sr)
    if not db_path.is_file():
        return {
            "applied": bool(apply),
            "at": _iso(ts),
            "counts": {"total": 0, "ghost": 0, "merged": 0, "cancelled": 0, "undecided": 0, "archived": 0, "skipped": 0},
            "archived": [],
            "would_archive": [],
            "undecided": [],
            "skipped": [],
        }

    store = RunStore(db_path, read_only=not apply)
    ready_rows = [
        r for r in store.list_runs(status="ready", limit=MAX_RUNS)
        if r.get("kind") in ("background", "scheduled")
        and not _ap(_sa(r)).get("repro")
        and (r.get("branch") or r.get("worktree"))
    ]
    work_index = _WorkIndex(db)
    hitl_map = _hitl_by_run(sr)

    counts = {"total": len(ready_rows), "ghost": 0, "merged": 0, "cancelled": 0, "undecided": 0, "archived": 0, "skipped": 0}
    archived: list[dict[str, Any]] = []
    would_archive: list[dict[str, Any]] = []
    undecided: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for row in ready_rows:
        info = _inspect_run(sr, row, work_index, hitl_map, resolve_repo)
        cls = info["classification"]
        counts[cls] += 1

        if cls == "undecided":
            ctx = _decision_context(
                info["repo"], info["branch"], info["branch_sha"], info["base_ref"],
                info["work_info"], info["hitl_status"], info["hitl_ids"],
                info["wt_exists"], info["branch_exists"], info["dirty_files"],
            )
            if info.get("multi"):
                ctx["repos"] = [
                    {
                        "name": ri["name"],
                        "repo": str(ri["repo"]) if ri["repo"] else None,
                        "branch_exists": ri["branch_exists"],
                        "is_merged": ri["is_merged"],
                        "merge_reason": ri["merge_reason"],
                    }
                    for ri in info["repo_infos"]
                ]
            if info["pending_messages"] is None:
                ctx["pending_messages_unreadable"] = True
            elif info["pending_messages"]:
                ctx["pending_messages"] = info["pending_messages"]
            undecided.append({
                "run_id": info["run_id"],
                "classification": "undecided",
                "branch": info["branch"],
                "worktree": str(info["wt_path"]) if info["wt_path"] else None,
                "context": ctx,
            })
            continue

        if not apply:
            entry: dict[str, Any] = {
                "run_id": info["run_id"],
                "classification": cls,
                "branch": info["branch"],
                "worktree": str(info["wt_path"]) if info["wt_path"] else None,
                "repo": str(info["repo"]) if info["repo"] else None,
                "intake_ref": info["work_info"].get("intake_ref"),
                "iteration_ref": info["work_info"].get("iteration_ref"),
            }
            if info["merge_reason"]:
                entry["merge_reason"] = info["merge_reason"]
                entry["merged_into"] = info["merged_into"]
            no_distinct = (
                (info["wt_exists"] and not info["all_repos_resolved"])
                or any(
                    ri["clone_exists"] and (ri["repo"] is None or ri["repo"].resolve() == ri["clone_path"].resolve())
                    for ri in info["repo_infos"]
                )
                if info.get("multi")
                else (info["wt_exists"] and not info["wt_is_main"]
                      and (info["repo"] is None or info["repo"].resolve() == info["wt_path"].resolve()))
            )
            if info["wt_exists"] and not info["wt_is_main"] and info["is_dirty"]:
                entry["would_skip"] = "dirty_worktree"
                entry["dirty_files"] = info["dirty_files"]
                skipped.append({**entry, "reason": "dirty_worktree", "worktree_preserved": True})
                counts["skipped"] += 1
            elif no_distinct:
                entry["would_skip"] = "no_distinct_repo"
                skipped.append({**entry, "reason": "no_distinct_repo", "worktree_preserved": True})
                counts["skipped"] += 1
            else:
                would_archive.append(entry)
            continue

        bucket, result = _apply_one(sr, store, info, ts)
        if bucket == "archived":
            archived.append(result)
            counts["archived"] += 1
        else:
            skipped.append(result)
            counts["skipped"] += 1

    res = {
        "applied": bool(apply),
        "at": _iso(ts),
        "counts": counts,
        "archived": archived,
        "would_archive": would_archive,
        "undecided": undecided,
        "skipped": skipped,
    }
    if apply:
        res["synced_done"] = sync_completed_work(sr, store=store, db=db, now=ts)
    return res
