"""Pure standard-library git worktree and handoff verification helpers (D-1f62f793)."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

_TRANSIENT_RESULT_FILES = frozenset({".loome-result.json", ".loome-repro.json"})
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
NEUTRAL_GIT_CONFIG = (
    "core.fsmonitor=false",
    "core.hooksPath=/dev/null",
    "core.alternateRefsCommand=",
    "core.untrackedCache=false",
    "core.sparseCheckout=false",
    "core.splitIndex=false",
    "commit.gpgSign=false",
    "protocol.ext.allow=never",
    "diff.external=",
    "core.pager=cat",
)


def neutral_git_args() -> list[str]:
    """Git `-c` flags neutralizing hooks, fsmonitor, filters, and alternate-refs in untrusted clones."""
    return [arg for cfg in NEUTRAL_GIT_CONFIG for arg in ("-c", cfg)]


def neutral_git_env(**extra: str) -> dict[str, str]:
    """Scrubbed environment for running git on untrusted worktrees/clones."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
    )
    env.update(extra)
    return env


def _has_symlink_inside(root: Path) -> bool:
    for here, dirs, files in os.walk(root):
        for name in (*dirs, *files):
            if os.path.islink(os.path.join(here, name)):
                return True
    return False


def validate_worktree_git(wt: Path) -> str | None:
    """Validate `.git` (dir or linked worktree file + gitdir/commondir) has no symlinks."""
    dot_git = wt / ".git"
    if dot_git.is_symlink():
        return "git_symlink"
    if dot_git.is_dir():
        return "git_symlink" if _has_symlink_inside(dot_git) else None
    if not dot_git.is_file():
        return "not_a_git_repo"
    try:
        raw = dot_git.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return "head_unreadable"
    if not raw.startswith("gitdir:"):
        return "not_a_git_repo"
    raw_gd = raw[len("gitdir:"):].strip()
    if not raw_gd:
        return "head_unreadable"
    gd = (wt / raw_gd) if not Path(raw_gd).is_absolute() else Path(raw_gd)
    if gd.is_symlink():
        return "git_symlink"
    if not gd.is_dir():
        return "head_unreadable"
    if _has_symlink_inside(gd):
        return "git_symlink"
    cm_file = gd / "commondir"
    if cm_file.is_symlink():
        return "git_symlink"
    if cm_file.is_file():
        try:
            raw_cd = cm_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return "head_unreadable"
        if not raw_cd:
            return "head_unreadable"
        cd = (gd / raw_cd) if not Path(raw_cd).is_absolute() else Path(raw_cd)
        if cd.is_symlink():
            return "git_symlink"
        if not cd.is_dir():
            return "head_unreadable"
        if _has_symlink_inside(cd):
            return "git_symlink"
    return None


def _lstat_rel(root: Path, rel: str) -> os.stat_result | None:
    """lstat of `root / rel`; None when missing or a parent component is a symlink."""
    cur = root
    for part in rel.split("/")[:-1]:
        cur = cur / part
        try:
            if not stat.S_ISDIR(os.lstat(cur).st_mode):
                return None
        except OSError:
            return None
    try:
        return os.lstat(root / rel)
    except OSError:
        return None


def _run_git_bytes(
    wt: Path, neutral: list[str], git_env: dict[str, str], *args: str, input_bytes: bytes | None = None,
    timeout: float = 15,
) -> subprocess.CompletedProcess[bytes] | None:
    try:
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "timeout": timeout,
            "env": git_env,
        }
        if input_bytes is None:
            kwargs["stdin"] = subprocess.DEVNULL
        else:
            kwargs["input"] = input_bytes
        return subprocess.run(["git", "-C", str(wt), *neutral, *args], **kwargs)
    except subprocess.TimeoutExpired:
        raise
    except (OSError, subprocess.SubprocessError):
        return None


def _inspect_dirty_files_once(
    wt: Path, head_sha: str, neutral: list[str], git_env: dict[str, str], *, timeout: float = 60,
) -> tuple[list[str], str | None]:
    """Compute dirty paths via neutralized plumbing (`--no-filters`) without running clean filters."""
    ls_tree = _run_git_bytes(wt, neutral, git_env, "ls-tree", "-r", "-z", "--full-tree", head_sha, timeout=timeout)
    if ls_tree is None or ls_tree.returncode != 0:
        return [], "status_failed"
    before: dict[str, tuple[str, str]] = {}
    for rec in ls_tree.stdout.split(b"\0"):
        if not rec:
            continue
        meta, raw_path = rec.split(b"\t", 1)
        mode_b, _kind_b, sha_b = meta.split(b" ")
        before[raw_path.decode("utf-8", "surrogateescape")] = (mode_b.decode(), sha_b.decode())

    cached = _run_git_bytes(wt, neutral, git_env, "ls-files", "-z", "--cached", timeout=timeout)
    others = _run_git_bytes(wt, neutral, git_env, "ls-files", "-z", "--others", "--exclude-standard", timeout=timeout)
    diff_idx = _run_git_bytes(wt, neutral, git_env, "diff-index", "--cached", "--name-only", "-z", head_sha, timeout=timeout)
    if any(p is None or p.returncode != 0 for p in (cached, others, diff_idx)):
        return [], "status_failed"

    cached_paths = {p.decode("utf-8", "surrogateescape") for p in cached.stdout.split(b"\0") if p}
    other_paths = {p.decode("utf-8", "surrogateescape") for p in others.stdout.split(b"\0") if p}
    dirty: set[str] = {p.decode("utf-8", "surrogateescape") for p in diff_idx.stdout.split(b"\0") if p}

    for rel in other_paths:
        clean_rel = rel.rstrip("/")
        if clean_rel in _TRANSIENT_RESULT_FILES and clean_rel not in before and clean_rel not in cached_paths:
            continue
        if clean_rel:
            dirty.add(clean_rel)

    regular_check: list[tuple[str, str]] = []
    for rel, (exp_mode, exp_sha) in before.items():
        if rel in dirty:
            continue
        if exp_mode == "160000":
            continue
        st = _lstat_rel(wt, rel)
        if st is None:
            dirty.add(rel)
            continue
        if stat.S_ISLNK(st.st_mode):
            if exp_mode != "120000":
                dirty.add(rel)
                continue
            target = os.readlink(wt / rel).encode("utf-8", "surrogateescape")
            h = _run_git_bytes(wt, neutral, git_env, "hash-object", "--no-filters", "--stdin",
                               input_bytes=target, timeout=timeout)
            if h is None or h.returncode != 0 or h.stdout.decode().strip() != exp_sha:
                dirty.add(rel)
        elif stat.S_ISREG(st.st_mode):
            cur_mode = "100755" if st.st_mode & 0o111 else "100644"
            if cur_mode != exp_mode:
                dirty.add(rel)
                continue
            regular_check.append((rel, exp_sha))
        else:
            dirty.add(rel)

    plain = [(rel, sha) for rel, sha in regular_check if not (rel.startswith('"') or any(c in rel for c in "\n\r"))]
    if plain:
        stdin_b = "".join(f"{rel}\n" for rel, _ in plain).encode("utf-8", "surrogateescape")
        batch = _run_git_bytes(wt, neutral, git_env, "hash-object", "--no-filters", "--stdin-paths",
                               input_bytes=stdin_b, timeout=timeout)
        if batch is None or batch.returncode != 0:
            return [], "status_failed"
        got = batch.stdout.decode().split()
        if len(got) != len(plain):
            return [], "status_failed"
        for (rel, exp_sha), cur_sha in zip(plain, got):
            if cur_sha != exp_sha:
                dirty.add(rel)
    for rel, exp_sha in regular_check:
        if rel.startswith('"') or any(c in rel for c in "\n\r"):
            try:
                data = (wt / rel).read_bytes()
            except OSError:
                dirty.add(rel)
                continue
            h = _run_git_bytes(wt, neutral, git_env, "hash-object", "--no-filters", "--stdin",
                               input_bytes=data, timeout=timeout)
            if h is None or h.returncode != 0 or h.stdout.decode().strip() != exp_sha:
                dirty.add(rel)

    return sorted(dirty), None


def _inspect_dirty_files(
    wt: Path, head_sha: str, neutral: list[str], git_env: dict[str, str], *, timeout: float = 60,
) -> tuple[list[str], str | None]:
    """Compute dirty paths via neutralized plumbing (`--no-filters`), retrying once on transient timeout."""
    for attempt in range(2):
        try:
            return _inspect_dirty_files_once(wt, head_sha, neutral, git_env, timeout=timeout)
        except subprocess.TimeoutExpired:
            if attempt == 0:
                continue
            return [], "status_timeout"
    return [], "status_timeout"


def _find_worktree_root(cwd: Path | str) -> Path | None:
    if not cwd:
        return None
    try:
        raw = Path(cwd).expanduser()
        if raw.is_symlink() and os.path.lexists(raw / ".git"):
            return raw
        here = raw.resolve()
    except OSError:
        return None
    for d in (here, *here.parents):
        if os.path.lexists(d / ".git"):
            return d
    return None


def _repo_root_for_worktree(wt: Path) -> str:
    dot = wt / ".git"
    if dot.is_dir():
        return str(wt)
    try:
        raw = dot.read_text(encoding="utf-8").strip()
        if raw.startswith("gitdir:"):
            raw_gd = raw[len("gitdir:"):].strip()
            gd = (wt / raw_gd) if not Path(raw_gd).is_absolute() else Path(raw_gd)
            cm = gd / "commondir"
            if cm.is_file():
                raw_cd = cm.read_text(encoding="utf-8").strip()
                cd = ((gd / raw_cd) if not Path(raw_cd).is_absolute() else Path(raw_cd)).resolve()
                if cd.name == ".git":
                    return str(cd.parent)
                return str(cd)
    except (OSError, UnicodeDecodeError):
        pass
    return str(wt)


def _validate_worktree_git_shallow(wt: Path) -> str | None:
    """Fast symlink check on `.git` / resolved gitdir / commondir without walking `.git/objects`."""
    dot_git = wt / ".git"
    if dot_git.is_symlink():
        return "git_symlink"
    if dot_git.is_dir():
        for name in ("HEAD", "index", "config", "objects", "refs", "commondir"):
            if (dot_git / name).is_symlink():
                return "git_symlink"
        return None
    if not dot_git.is_file():
        return "not_a_git_repo"
    try:
        raw = dot_git.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return "head_unreadable"
    if not raw.startswith("gitdir:"):
        return "not_a_git_repo"
    raw_gd = raw[len("gitdir:"):].strip()
    if not raw_gd:
        return "head_unreadable"
    gd = (wt / raw_gd) if not Path(raw_gd).is_absolute() else Path(raw_gd)
    if gd.is_symlink():
        return "git_symlink"
    if not gd.is_dir():
        return "head_unreadable"
    for name in ("HEAD", "index", "config", "objects", "refs", "commondir"):
        if (gd / name).is_symlink():
            return "git_symlink"
    cm_file = gd / "commondir"
    if cm_file.is_file():
        try:
            raw_cd = cm_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return "head_unreadable"
        if not raw_cd:
            return "head_unreadable"
        cd = (gd / raw_cd) if not Path(raw_cd).is_absolute() else Path(raw_cd)
        if cd.is_symlink():
            return "git_symlink"
        if not cd.is_dir():
            return "head_unreadable"
        for name in ("config", "objects", "refs"):
            if (cd / name).is_symlink():
                return "git_symlink"
    return None


def _dirty_digest(
    wt: Path, dirty_files: list[str], neutral: list[str], git_env: dict[str, str], *, timeout: float = 5,
) -> tuple[str | None, str | None]:
    """Hash current working-tree state for `dirty_files` using neutralized `--no-filters` plumbing."""
    entries: list[list[str]] = []
    regular: list[tuple[str, str]] = []
    for rel in dirty_files[:200]:
        st = _lstat_rel(wt, rel)
        if st is None:
            entries.append([rel, "missing", ""])
        elif stat.S_ISLNK(st.st_mode):
            try:
                entries.append([rel, "symlink", os.readlink(wt / rel)])
            except OSError:
                return None, "status_failed"
        elif stat.S_ISREG(st.st_mode):
            mode = "100755" if st.st_mode & 0o111 else "100644"
            if rel.startswith('"') or any(c in rel for c in "\n\r"):
                try:
                    data = (wt / rel).read_bytes()
                except OSError:
                    return None, "status_failed"
                try:
                    h = _run_git_bytes(wt, neutral, git_env, "hash-object", "--no-filters", "--stdin",
                                       input_bytes=data, timeout=timeout)
                except subprocess.TimeoutExpired:
                    return None, "status_timeout"
                if h is None or h.returncode != 0:
                    return None, "status_failed"
                sha = h.stdout.decode().strip()
                if not sha:
                    return None, "status_failed"
                entries.append([rel, mode, sha])
            else:
                regular.append((rel, mode))
        else:
            entries.append([rel, "other", str(st.st_mode)])
    if regular:
        stdin_b = "".join(f"{rel}\n" for rel, _ in regular).encode("utf-8", "surrogateescape")
        try:
            batch = _run_git_bytes(wt, neutral, git_env, "hash-object", "--no-filters", "--stdin-paths",
                                   input_bytes=stdin_b, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None, "status_timeout"
        if batch is None or batch.returncode != 0:
            return None, "status_failed"
        got = batch.stdout.decode().split()
        if len(got) != len(regular):
            return None, "status_failed"
        for (rel, mode), cur_sha in zip(regular, got):
            if not cur_sha:
                return None, "status_failed"
            entries.append([rel, mode, cur_sha])
    entries.sort()
    raw = "\n".join("\t".join(item) for item in entries).encode("utf-8", "surrogateescape")
    return "sha256:" + hashlib.sha256(raw).hexdigest(), None


def inspect_worktree_state(cwd: Path | str | None) -> dict[str, Any] | None:
    """Lightweight, neutralized, symlink-safe worktree inspection (no `base_sha` required).

    Returns `None` when `cwd` is not inside a git worktree; otherwise returns
    `{repo, worktree, branch, head_sha, dirty_files, diff_stat_sha, error}`.
    """
    wt = _find_worktree_root(cwd) if cwd else None
    if wt is None:
        return None
    if wt.is_symlink() or not wt.is_dir():
        return {"repo": str(wt), "worktree": str(wt), "branch": None, "head_sha": None,
                "dirty_files": [], "diff_stat_sha": None, "error": "git_symlink"}
    git_err = _validate_worktree_git_shallow(wt)
    if git_err == "not_a_git_repo":
        return None
    repo_path = _repo_root_for_worktree(wt)
    if git_err is not None:
        return {"repo": repo_path, "worktree": str(wt), "branch": None, "head_sha": None,
                "dirty_files": [], "diff_stat_sha": None, "error": git_err}
    neutral = neutral_git_args()
    git_env = neutral_git_env()
    try:
        head = _run_git_bytes(wt, neutral, git_env, "rev-parse", "--verify", "HEAD", timeout=5)
    except subprocess.TimeoutExpired:
        return {"repo": repo_path, "worktree": str(wt), "branch": None, "head_sha": None,
                "dirty_files": [], "diff_stat_sha": None, "error": "status_timeout"}
    if head is None or head.returncode != 0 or not head.stdout.strip():
        return {"repo": repo_path, "worktree": str(wt), "branch": None, "head_sha": None,
                "dirty_files": [], "diff_stat_sha": None, "error": "head_unreadable"}
    head_sha = head.stdout.decode("utf-8", "replace").strip()
    try:
        br = _run_git_bytes(wt, neutral, git_env, "symbolic-ref", "--short", "-q", "HEAD", timeout=5)
    except subprocess.TimeoutExpired:
        br = None
    branch = br.stdout.decode("utf-8", "replace").strip() if br and br.returncode == 0 else None
    branch = branch or None
    dirty_files, dirty_err = _inspect_dirty_files(wt, head_sha, neutral, git_env, timeout=5)
    if dirty_err is not None:
        return {"repo": repo_path, "worktree": str(wt), "branch": branch, "head_sha": head_sha,
                "dirty_files": [], "diff_stat_sha": None, "error": dirty_err}
    diff_stat_sha: str | None = None
    if dirty_files:
        diff_stat_sha, digest_err = _dirty_digest(wt, dirty_files, neutral, git_env, timeout=5)
        if digest_err is not None:
            return {"repo": repo_path, "worktree": str(wt), "branch": branch, "head_sha": head_sha,
                    "dirty_files": [], "diff_stat_sha": None, "error": digest_err}
    return {
        "repo": repo_path,
        "worktree": str(wt),
        "branch": branch,
        "head_sha": head_sha,
        "dirty_files": dirty_files[:50],
        "diff_stat_sha": diff_stat_sha,
        "error": None,
    }


def verify_observed_handoff(worktree: str | Path | None, base_sha: str | None = None) -> dict[str, Any]:
    """Inspect git commits ahead of `base_sha` and working-tree diff to corroborate `done`.

    Returns `{"commits_ahead": int, "dirty_files": list[str], "verified": bool, ...}`.
    `verified` is True only when `worktree` is a readable git checkout, `base_sha` resolves,
    there is at least 1 commit ahead of `base_sha`, and no uncommitted dirty files remain.
    Uses symlink validation and neutralized git plumbing (`--no-filters`) so untrusted repo
    configs/filters/symlinks never execute.
    """
    if not worktree:
        return {"commits_ahead": 0, "dirty_files": [], "verified": False, "error": "worktree_missing"}
    wt = Path(worktree)
    if wt.is_symlink() or not wt.is_dir():
        return {"commits_ahead": 0, "dirty_files": [], "verified": False, "error": "worktree_missing"}
    if git_err := validate_worktree_git(wt):
        return {"commits_ahead": 0, "dirty_files": [], "verified": False, "error": git_err}
    neutral = neutral_git_args()
    git_env = neutral_git_env()
    try:
        head = subprocess.run(
            ["git", "-C", str(wt), *neutral, "rev-parse", "--verify", "HEAD"],
            capture_output=True, text=True, timeout=15, env=git_env,
        )
    except (OSError, subprocess.SubprocessError):
        return {"commits_ahead": 0, "dirty_files": [], "verified": False, "error": "git_failed"}
    if head.returncode != 0 or not head.stdout.strip():
        return {"commits_ahead": 0, "dirty_files": [], "verified": False, "error": "head_unreadable"}
    head_sha = head.stdout.strip()
    dirty_files, dirty_err = _inspect_dirty_files(wt, head_sha, neutral, git_env)
    if dirty_err is not None:
        return {"commits_ahead": 0, "dirty_files": [], "verified": False, "head_sha": head_sha, "error": dirty_err}
    commits_ahead = 0
    error: str | None = None
    if base_sha is not None and base_sha != "":
        clean_base = base_sha.strip() if isinstance(base_sha, str) else ""
        if not clean_base or clean_base.startswith("-") or not _HEX_SHA_RE.fullmatch(clean_base):
            error = "bad_base_sha"
        else:
            try:
                cnt = subprocess.run(
                    ["git", "-C", str(wt), *neutral, "rev-list", "--count", "--end-of-options",
                     f"{clean_base}..HEAD"],
                    capture_output=True, text=True, timeout=15, env=git_env,
                )
                if cnt.returncode == 0:
                    commits_ahead = int((cnt.stdout or "0").strip() or 0)
                else:
                    error = "bad_base_sha"
            except (OSError, subprocess.SubprocessError, ValueError):
                error = "rev_list_failed"
    else:
        error = "no_base_sha"
    verified = error is None and commits_ahead > 0 and not dirty_files
    out: dict[str, Any] = {
        "commits_ahead": commits_ahead,
        "dirty_files": dirty_files[:50],
        "verified": verified,
        "head_sha": head_sha,
    }
    if base_sha:
        out["base_sha"] = base_sha
    if error is not None:
        out["error"] = error
    return out


def repo_entries(row: dict[str, Any], ap: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Normalized repo clone entries for single-repo (legacy or new) and multi-repo runs."""
    if ap is None:
        sa = row.get("start_args") if isinstance(row.get("start_args"), dict) else {}
        ap = sa.get("autopilot") if isinstance(sa.get("autopilot"), dict) else {}
    raw = ap.get("repos")
    if isinstance(raw, list):
        return [{**e, "branch": e.get("branch") or row.get("branch")} for e in raw if isinstance(e, dict)]
    if ap.get("repo"):
        return [{
            "name": Path(ap["repo"]).name,
            "repo": ap["repo"],
            "clone": ap.get("clone") or row.get("worktree"),
            "base": ap.get("base"),
            "branch": row.get("branch"),
        }]
    return []


def _is_entry_saved(ap: dict[str, Any], path: str | Path, repo: str | None = None) -> bool:
    bb = ap.get("brought_back")
    if bb is True:
        return True
    if isinstance(bb, (list, tuple, set)) and str(path) in {str(x) for x in bb}:
        return True
    save = ap.get("save")
    if not isinstance(save, dict) or save.get("state") != "saved":
        return False
    save_repos = save.get("repos")
    if isinstance(save_repos, dict):
        for key in (repo, path):
            if key and isinstance(save_repos.get(str(key)), dict):
                return save_repos[str(key)].get("state") == "saved"
        return False
    if isinstance(save_repos, list):
        for rec in save_repos:
            if not isinstance(rec, dict):
                continue
            if (repo and rec.get("repo") == repo) or rec.get("clone") == str(path):
                return rec.get("state") == "saved"
        return False
    return True


def verify_worktrees_clean(row: dict[str, Any], ap: dict[str, Any] | None = None) -> str | None:
    """Verify single-repo or multi-repo worktree(s) have no unsaved dirty files or unpushed commits.

    Returns None when clean/saved, or an error code string (`unsaved_work`, `head_unreadable`, etc.).
    """
    if ap is None:
        sa = row.get("start_args") if isinstance(row.get("start_args"), dict) else {}
        ap = sa.get("autopilot") if isinstance(sa.get("autopilot"), dict) else {}
    entries = repo_entries(row, ap)
    targets: list[tuple[str | Path, str | None, str | None]] = []
    if entries:
        for entry in entries:
            clone = entry.get("clone")
            if clone and Path(clone).exists() and os.path.lexists(Path(clone) / ".git"):
                targets.append((clone, entry.get("base"), entry.get("repo")))
    else:
        wt = row.get("worktree")
        if wt and Path(wt).exists() and os.path.lexists(Path(wt) / ".git"):
            targets.append((wt, ap.get("base"), ap.get("repo")))

    for path, base_sha, repo in targets:
        obs = verify_observed_handoff(path, base_sha)
        err = obs.get("error")
        if err and not (err == "no_base_sha" and base_sha in (None, "")):
            return str(err)
        if obs.get("dirty_files"):
            return "unsaved_work"
        if obs.get("commits_ahead", 0) > 0 and not _is_entry_saved(ap, path, repo):
            return "unsaved_work"
    return None
