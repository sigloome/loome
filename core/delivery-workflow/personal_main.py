"""Personal main branch (`<prefix>/<user>/master`): status, rebuild and automatic push.

In shared repositories whose upstream main/master is controlled by others (requires
MR review or maintainer approval), verified unmerged local branches are integrated
into the user's personal main branch `<prefix>/<user>/master` (default
`loome/<user>/master`), rebuilt cleanly from upstream main on each sync and pushed
automatically with `--force-with-lease`.

Rebuilding always runs inside a temporary detached git worktree with repo-local
hooks isolated so the shared checkout and other active worktrees are never touched.
Python standard library only.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_STORE_DIR = Path(__file__).resolve().parent.parent / "store"
if str(_STORE_DIR) not in sys.path:
    sys.path.append(str(_STORE_DIR))
import model as store_model  # noqa: E402

import config as cfg

DEFAULT_PREFIX = "loome"
SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_REMOTE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RESERVED_BRANCHES = frozenset({"main", "master", "prod", "production", "develop", "dev", "HEAD"})
EXCLUDED_PREFIXES = ("backup/", "archive/", "proto/", "release/", "hotfix/", "ci-", "ci/")


class PersonalMainError(Exception):
    def __init__(self, message: str, code: str = "git", extra: dict | None = None):
        super().__init__(message)
        self.code = code
        self.extra = extra or {}


def _git(repo: Path, *args: str, check: bool = True, env: dict | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env=env,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise PersonalMainError(f"git {' '.join(args[:3])} failed: {detail}", "git")
    return proc


def resolve_repo(repo_arg: str | None) -> Path:
    """Resolve the git top-level checkout for --repo (or cwd)."""
    start = Path(repo_arg).expanduser() if repo_arg else Path.cwd()
    if not start.exists():
        raise PersonalMainError(f"repo path does not exist: {start}", "usage")
    proc = _git(start, "rev-parse", "--show-toplevel", check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise PersonalMainError(f"not a git repository: {start}", "usage")
    return Path(proc.stdout.strip()).resolve()


def _canonical_repo_name(repo: Path) -> str:
    """Return the main repository directory name even when `repo` is a linked worktree."""
    proc = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
    if proc.returncode == 0 and proc.stdout.strip():
        common = Path(proc.stdout.strip()).resolve()
        if common.name == ".git" and common.parent.name:
            return common.parent.name
    return repo.name


def _user_loome_config() -> dict:
    path = Path(os.path.expanduser("~")) / ".loome" / "config" / "loome.json"
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _sanitize_segment(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw.strip()).strip("-.")
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    if cleaned.endswith(".lock"):
        cleaned = cleaned[:-5].rstrip("-.")
    return cleaned[:64]


def _validate_segment(label: str, value: str) -> str:
    val = value.strip()
    if (
        not SAFE_SEGMENT.match(val)
        or ".." in val
        or val.endswith(".")
        or val.endswith(".lock")
    ):
        raise PersonalMainError(
            f"invalid personal main {label} {value!r}: must be a safe single git ref segment "
            f"(matching {SAFE_SEGMENT.pattern}, without '..', trailing '.', or '.lock')",
            "usage",
        )
    return val


def _validate_remote(remote: str) -> str:
    val = remote.strip()
    if not SAFE_REMOTE.match(val) or ".." in val or val.endswith("."):
        raise PersonalMainError(f"invalid remote name {remote!r}", "usage")
    return val


def _resolve_prefix(conf: cfg.Config, repo: Path, explicit: str | None, user_cfg: dict) -> str:
    if explicit is not None:
        return _validate_segment("prefix", explicit)
    repos_cfg = conf.delivery.get("repositories")
    repo_key = _canonical_repo_name(repo)
    repo_cfg = None
    if isinstance(repos_cfg, dict):
        repo_cfg = repos_cfg.get(repo_key) or repos_cfg.get(repo.name)
    pm_cfg = conf.delivery.get("personal_main")
    user_pm = user_cfg.get("personal_main") if isinstance(user_cfg.get("personal_main"), dict) else {}
    prefix = (
        (repo_cfg.get("personal_main_prefix") if isinstance(repo_cfg, dict) else None)
        or (pm_cfg.get("prefix") if isinstance(pm_cfg, dict) else None)
        or user_pm.get("prefix")
        or DEFAULT_PREFIX
    )
    return _validate_segment("prefix", str(prefix))


def _resolve_user(conf: cfg.Config, repo: Path, explicit: str | None, user_cfg: dict) -> str:
    if explicit is not None:
        return _validate_segment("user", explicit)
    pm_cfg = conf.delivery.get("personal_main")
    user_pm = user_cfg.get("personal_main") if isinstance(user_cfg.get("personal_main"), dict) else {}
    candidate = (
        (pm_cfg.get("user") if isinstance(pm_cfg, dict) else None)
        or user_pm.get("user")
        or (user_cfg.get("user") if isinstance(user_cfg.get("user"), str) else None)
    )
    if not candidate:
        email = _git(repo, "config", "--get", "user.email", check=False).stdout.strip()
        if email and "@" in email:
            candidate = email.split("@", 1)[0]
    if not candidate:
        name = _git(repo, "config", "--get", "user.name", check=False).stdout.strip()
        if name:
            candidate = _sanitize_segment(name)
    if not candidate:
        raise PersonalMainError(
            "could not determine a valid username; pass --user <username> or configure git user.email",
            "usage",
        )
    return _validate_segment("user", str(candidate))


def validate_target_branch(repo: Path, prefix: str, user: str) -> str:
    clean_prefix = _validate_segment("prefix", prefix)
    clean_user = _validate_segment("user", user)
    branch = f"{clean_prefix}/{clean_user}/master"
    parts = branch.split("/")
    if len(parts) != 3 or parts[2] != "master" or branch in RESERVED_BRANCHES:
        raise PersonalMainError(f"refusing unsafe target branch: {branch!r}", "usage")
    chk = _git(repo, "check-ref-format", "--branch", branch, check=False)
    if chk.returncode != 0:
        raise PersonalMainError(f"invalid git branch name: {branch!r}", "usage")
    return branch


def _auto_push_enabled(user_cfg: dict, no_push: bool) -> tuple[bool, str | None]:
    if no_push:
        return False, "flag:--no-push"
    user_pm = user_cfg.get("personal_main")
    if isinstance(user_pm, dict) and isinstance(user_pm.get("push"), bool):
        if user_pm["push"]:
            return True, None
        return False, "config:personal_main.push=false"
    sync_cfg = user_cfg.get("sync")
    if isinstance(sync_cfg, dict) and sync_cfg.get("push") is False:
        return False, "config:sync.push=false"
    return True, None


def _remote_exists(repo: Path, remote: str) -> bool:
    proc = _git(repo, "remote", "get-url", "--", remote, check=False)
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _ref_sha(repo: Path, ref: str) -> str | None:
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def _resolve_base(repo: Path, remote: str, explicit_base: str | None) -> tuple[str, str, str]:
    """Return (base_ref, base_sha, base_short_name)."""
    if explicit_base is not None:
        val = explicit_base.strip()
        if not val or val.startswith("-"):
            raise PersonalMainError(f"invalid base ref: {explicit_base!r}", "usage")
        sha = _ref_sha(repo, val)
        if not sha:
            raise PersonalMainError(f"base ref not found: {val}", "usage")
        short = val.rsplit("/", 1)[-1]
        return val, sha, short

    if _remote_exists(repo, remote):
        sym = _git(repo, "symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD", check=False)
        if sym.returncode == 0 and sym.stdout.strip():
            full = sym.stdout.strip()
            ref_name = full[len("refs/remotes/"):] if full.startswith("refs/remotes/") else full
            sha = _ref_sha(repo, full)
            if sha:
                return ref_name, sha, ref_name.rsplit("/", 1)[-1]
        for name in ("main", "master"):
            ref = f"{remote}/{name}"
            sha = _ref_sha(repo, f"refs/remotes/{ref}")
            if sha:
                return ref, sha, name

    for name in ("main", "master"):
        sha = _ref_sha(repo, f"refs/heads/{name}")
        if sha:
            return name, sha, name

    raise PersonalMainError(
        f"could not determine upstream main branch (remote {remote!r}); pass --base <ref>",
        "usage",
    )


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    proc = _git(repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
    return proc.returncode == 0


def _has_unmerged_patches(repo: Path, base_sha: str, branch_sha: str) -> bool:
    count_proc = _git(repo, "rev-list", "--count", f"{base_sha}..{branch_sha}", check=False)
    if count_proc.returncode != 0 or int(count_proc.stdout.strip() or "0") == 0:
        return False
    cherry = _git(repo, "cherry", base_sha, branch_sha, check=False)
    if cherry.returncode != 0:
        return True
    return any(line.startswith("+ ") for line in cherry.stdout.splitlines())


def _is_excluded_branch(
    name: str,
    target_branch: str,
    base_short: str,
    prefix: str,
    user: str,
    *,
    repo_name: str = "",
    delivery_cfg: dict | None = None,
) -> bool:
    if name == target_branch or name == base_short or name in RESERVED_BRANCHES:
        return True
    for bad in EXCLUDED_PREFIXES:
        if name.startswith(bad):
            return True
    if delivery_cfg is not None and store_model.is_branch_protected(repo_name, name, delivery_cfg):
        return True
    # Keep this user's own session branches `<prefix>/<user>/*` (other than `/master`),
    # but exclude other users' personal branches under `<prefix>/`.
    if name.startswith(f"{prefix}/") and not name.startswith(f"{prefix}/{user}/"):
        return True
    return False


def _commit_timestamp(repo: Path, sha: str) -> int:
    proc = _git(repo, "show", "-s", "--format=%ct", sha, check=False)
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return 0


def _discover_branches(
    repo: Path,
    base_sha: str,
    base_short: str,
    target_branch: str,
    prefix: str,
    user: str,
    explicit_branches: list[str] | None,
    *,
    delivery_cfg: dict | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Return (selected_branches, subsumed_branches, warnings)."""
    warnings: list[str] = []
    candidates: list[dict[str, Any]] = []
    target_full_ref = f"refs/heads/{target_branch}"

    if explicit_branches:
        seen: set[str] = set()
        for raw in explicit_branches:
            name = raw.strip()
            if not name or name in seen:
                continue
            seen.add(name)
            if name.startswith("-"):
                raise PersonalMainError(f"invalid branch name: {name!r}", "usage")
            sym = _git(repo, "rev-parse", "--symbolic-full-name", name, check=False).stdout.strip()
            if name in (target_branch, target_full_ref) or sym == target_full_ref:
                raise PersonalMainError(
                    f"cannot merge personal main branch {target_branch!r} into itself",
                    "usage",
                )
            sha = _ref_sha(repo, f"refs/heads/{name}") or _ref_sha(repo, name)
            if not sha:
                raise PersonalMainError(f"branch not found: {name}", "usage")
            if not _has_unmerged_patches(repo, base_sha, sha):
                warnings.append(f"{name}: already in base, skipped")
                continue
            candidates.append({"name": name, "sha": sha, "explicit": True})
    else:
        fmt = "%(refname:short)\t%(objectname)"
        proc = _git(repo, "for-each-ref", f"--format={fmt}", "refs/heads/")
        for line in proc.stdout.splitlines():
            if "\t" not in line:
                continue
            name, sha = line.split("\t", 1)
            if _is_excluded_branch(
                name, target_branch, base_short, prefix, user,
                repo_name=_canonical_repo_name(repo), delivery_cfg=delivery_cfg,
            ):
                continue
            if not _has_unmerged_patches(repo, base_sha, sha):
                continue
            candidates.append({"name": name, "sha": sha, "explicit": False})

    # Deduplicate same-commit branches and ancestors already contained in another candidate.
    if explicit_branches:
        unique_explicit: list[dict[str, Any]] = []
        subsumed: list[dict[str, Any]] = []
        by_sha: dict[str, str] = {}
        for item in candidates:
            if item["sha"] in by_sha:
                subsumed.append({"name": item["name"], "sha": item["sha"],
                                 "by": by_sha[item["sha"]], "reason": "same_commit"})
                continue
            by_sha[item["sha"]] = item["name"]
            unique_explicit.append(item)

        # Preserve caller order for non-ancestor tips while dropping branches already
        # contained in another explicitly requested branch so reruns stay idempotent.
        selected: list[dict[str, Any]] = []
        for item in unique_explicit:
            superset = None
            for other in unique_explicit:
                if other["sha"] == item["sha"]:
                    continue
                if _is_ancestor(repo, item["sha"], other["sha"]):
                    superset = other["name"]
                    break
            if superset is not None:
                subsumed.append({"name": item["name"], "sha": item["sha"],
                                 "by": superset, "reason": "ancestor"})
            else:
                selected.append({"name": item["name"], "sha": item["sha"]})
        return selected, subsumed, warnings

    def _canonical_key(item: dict[str, Any]) -> tuple[int, int, str]:
        own_ns = 0 if item["name"].startswith(f"{prefix}/{user}/") else 1
        return (own_ns, len(item["name"]), item["name"])

    # Step 1: collapse identical commits deterministically.
    by_sha_group: dict[str, list[dict[str, Any]]] = {}
    for item in candidates:
        by_sha_group.setdefault(item["sha"], []).append(item)

    unique_tips: list[dict[str, Any]] = []
    subsumed = []
    for sha, group in by_sha_group.items():
        group.sort(key=_canonical_key)
        winner = group[0]
        unique_tips.append(winner)
        for loser in group[1:]:
            subsumed.append({"name": loser["name"], "sha": sha,
                             "by": winner["name"], "reason": "same_commit"})

    # Step 2: drop strict ancestors of another candidate tip.
    selected_raw: list[dict[str, Any]] = []
    for item in unique_tips:
        superset = None
        for other in unique_tips:
            if other["sha"] == item["sha"]:
                continue
            if _is_ancestor(repo, item["sha"], other["sha"]):
                superset = other["name"]
                break
        if superset is not None:
            subsumed.append({"name": item["name"], "sha": item["sha"],
                             "by": superset, "reason": "ancestor"})
        else:
            selected_raw.append(item)

    selected_raw.sort(key=lambda it: (_commit_timestamp(repo, it["sha"]), it["name"]))
    subsumed.sort(key=lambda it: it["name"])
    selected = [{"name": it["name"], "sha": it["sha"]} for it in selected_raw]
    return selected, subsumed, warnings


def _worktree_holding_branch(repo: Path, branch: str) -> Path | None:
    target_ref = f"refs/heads/{branch}"
    proc = _git(repo, "worktree", "list", "--porcelain")
    current_wt: Path | None = None
    for line in proc.stdout.splitlines() + [""]:
        if line.startswith("worktree "):
            current_wt = Path(line[len("worktree "):].strip())
        elif line.startswith("branch ") and line[len("branch "):].strip() == target_ref:
            return current_wt
        elif line == "":
            current_wt = None
    return None


def _check_holding_worktree(repo: Path, holding_wt: Path | None, target: str) -> None:
    if holding_wt is None:
        return
    if not holding_wt.is_dir():
        raise PersonalMainError(
            f"personal main branch {target!r} is registered to a missing worktree {holding_wt}",
            "state",
            extra={
                "worktree": str(holding_wt),
                "next_command": f"git -C {shlex.quote(str(repo))} worktree prune",
            },
        )
    proc = _git(holding_wt, "status", "--porcelain", check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise PersonalMainError(
            f"failed to inspect worktree {holding_wt} holding {target!r}: {detail}",
            "state",
            extra={"worktree": str(holding_wt)},
        )
    if proc.stdout.strip():
        raise PersonalMainError(
            f"personal main branch {target!r} is checked out with uncommitted changes in {holding_wt}",
            "state",
            extra={
                "worktree": str(holding_wt),
                "next_command": f"git -C {shlex.quote(str(holding_wt))} status",
            },
        )


def _matches_existing_rebuild(
    repo: Path, existing_sha: str | None, base_sha: str, branches: list[dict[str, Any]]
) -> bool:
    """Return True if existing_sha is already the exact `--no-ff` rebuild of base_sha + branches."""
    if not existing_sha:
        return False
    if not branches:
        return existing_sha == base_sha
    cur = existing_sha
    found_second_parents: list[str] = []
    for _ in range(len(branches)):
        proc = _git(repo, "rev-list", "--parents", "-n", "1", cur, check=False)
        if proc.returncode != 0:
            return False
        parts = proc.stdout.strip().split()
        if len(parts) != 3:
            return False
        cur = parts[1]
        found_second_parents.append(parts[2])
    if cur != base_sha:
        return False
    found_second_parents.reverse()
    return found_second_parents == [b["sha"] for b in branches]


def _git_identity_args(repo: Path, user: str) -> list[str]:
    args: list[str] = []
    if not _git(repo, "config", "--get", "user.name", check=False).stdout.strip():
        args.extend(["-c", f"user.name={user}"])
    if not _git(repo, "config", "--get", "user.email", check=False).stdout.strip():
        args.extend(["-c", f"user.email={user}@loome.local"])
    return args


def _format_sync_command(
    repo: Path,
    *,
    remote: str,
    base: str | None,
    prefix: str | None,
    user: str | None,
    branches: list[str] | None,
) -> str:
    parts = [
        "python3", "-B", "~/.loome/core/delivery-workflow/delivery.py",
        "personal-main", "sync", "--repo", shlex.quote(str(repo)),
    ]
    if remote != "origin":
        parts.extend(["--remote", shlex.quote(remote)])
    if base is not None:
        parts.extend(["--base", shlex.quote(base)])
    if prefix is not None:
        parts.extend(["--prefix", shlex.quote(prefix)])
    if user is not None:
        parts.extend(["--user", shlex.quote(user)])
    for b in branches or ():
        parts.extend(["--branch", shlex.quote(b)])
    return " ".join(parts)


def status(
    conf: cfg.Config,
    *,
    repo_arg: str | None = None,
    remote: str = "origin",
    base: str | None = None,
    prefix: str | None = None,
    user: str | None = None,
    branches: list[str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Read-only inspection of the personal main branch and unmerged local work."""
    repo = resolve_repo(repo_arg)
    clean_remote = _validate_remote(remote)
    user_cfg = _user_loome_config()
    resolved_prefix = _resolve_prefix(conf, repo, prefix, user_cfg)
    resolved_user = _resolve_user(conf, repo, user, user_cfg)
    target = validate_target_branch(repo, resolved_prefix, resolved_user)
    base_ref, base_sha, base_short = _resolve_base(repo, clean_remote, base)
    selected, subsumed, warnings = _discover_branches(
        repo, base_sha, base_short, target, resolved_prefix, resolved_user, branches,
        delivery_cfg=getattr(conf, "delivery", None),
    )
    local_tip = _ref_sha(repo, f"refs/heads/{target}")
    has_remote = _remote_exists(repo, clean_remote)
    remote_tip = _ref_sha(repo, f"refs/remotes/{clean_remote}/{target}") if has_remote else None
    up_to_date_local = _matches_existing_rebuild(repo, local_tip, base_sha, selected)
    up_to_date_remote = bool(local_tip and remote_tip == local_tip) if has_remote else None
    push_default, push_disabled_reason = _auto_push_enabled(user_cfg, no_push=False)
    auto_push = push_default and has_remote

    if up_to_date_local and (up_to_date_remote is True or not auto_push):
        verdict = "up_to_date"
    elif up_to_date_local and auto_push:
        verdict = "push_needed"
    else:
        verdict = "sync_needed"

    sync_cmd = _format_sync_command(
        repo, remote=clean_remote, base=base, prefix=prefix, user=user, branches=branches,
    )
    return {
        "repo": str(repo),
        "branch": target,
        "remote": clean_remote if has_remote else None,
        "base": base_ref,
        "base_sha": base_sha,
        "local_tip": local_tip,
        "remote_tip": remote_tip,
        "branches": selected,
        "subsumed_branches": subsumed,
        "up_to_date_local": up_to_date_local,
        "up_to_date_remote": up_to_date_remote,
        "auto_push": auto_push,
        "auto_push_disabled_reason": push_disabled_reason,
        "verdict": verdict,
        "next_command": None if verdict == "up_to_date" else sync_cmd,
    }, warnings


def sync(
    conf: cfg.Config,
    *,
    repo_arg: str | None = None,
    remote: str = "origin",
    base: str | None = None,
    prefix: str | None = None,
    user: str | None = None,
    branches: list[str] | None = None,
    dry_run: bool = False,
    no_fetch: bool = False,
    no_push: bool = False,
    archive: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Rebuild `<prefix>/<user>/master` from upstream main + unmerged branches and auto-push."""
    repo = resolve_repo(repo_arg)
    clean_remote = _validate_remote(remote)
    user_cfg = _user_loome_config()
    resolved_prefix = _resolve_prefix(conf, repo, prefix, user_cfg)
    resolved_user = _resolve_user(conf, repo, user, user_cfg)
    target = validate_target_branch(repo, resolved_prefix, resolved_user)
    has_remote = _remote_exists(repo, clean_remote)
    warnings: list[str] = []

    if not dry_run and not no_fetch and has_remote:
        _git(repo, "fetch", "--prune", "--", clean_remote)

    base_ref, base_sha, base_short = _resolve_base(repo, clean_remote, base)
    selected, subsumed, disc_warnings = _discover_branches(
        repo, base_sha, base_short, target, resolved_prefix, resolved_user, branches,
        delivery_cfg=getattr(conf, "delivery", None),
    )
    warnings.extend(disc_warnings)

    previous_tip = _ref_sha(repo, f"refs/heads/{target}")
    remote_tip = _ref_sha(repo, f"refs/remotes/{clean_remote}/{target}") if has_remote else None
    should_push, push_disabled_reason = _auto_push_enabled(user_cfg, no_push=no_push)
    if should_push and not has_remote:
        should_push = False
        push_disabled_reason = f"no_remote:{clean_remote}"
        warnings.append(f"remote {clean_remote!r} not configured; rebuilt locally without pushing")

    # Validate any worktree holding the personal main branch upfront (including dry-run).
    holding_wt = _worktree_holding_branch(repo, target)
    _check_holding_worktree(repo, holding_wt, target)

    already_rebuilt = _matches_existing_rebuild(repo, previous_tip, base_sha, selected)
    if dry_run:
        return {
            "dry_run": True,
            "repo": str(repo),
            "branch": target,
            "remote": clean_remote if has_remote else None,
            "base": base_ref,
            "base_sha": base_sha,
            "previous_tip": previous_tip,
            "remote_tip": remote_tip,
            "branches": selected,
            "subsumed_branches": subsumed,
            "would_rebuild": not already_rebuilt,
            "would_push": should_push and (not already_rebuilt or remote_tip != previous_tip),
            "push_disabled_reason": push_disabled_reason,
            "verdict": "dry_run",
        }, warnings

    # Keep an isolated empty hooks directory alive across temp worktree rebuild,
    # holding-worktree checkout, and push so repo-local hooks (e.g. husky) never run.
    tmp_dir = Path(tempfile.mkdtemp(prefix="loome-personal-main-"))
    empty_hooks = tmp_dir / "empty-hooks"
    empty_hooks.mkdir()
    tmp_wt = tmp_dir / "wt"
    wt_added = False
    hooks_cfg = ["-c", f"core.hooksPath={empty_hooks}"]
    try:
        rebuilt = False
        if already_rebuilt:
            new_sha = previous_tip
        else:
            rebuilt = True
            if not selected:
                new_sha = base_sha
            else:
                id_args = _git_identity_args(repo, resolved_user)
                _git(repo, *hooks_cfg, "worktree", "add", "--detach", str(tmp_wt), base_sha)
                wt_added = True
                for item in selected:
                    msg = f"chore(loome): sync {item['name']} into {target}"
                    proc = _git(
                        tmp_wt, *hooks_cfg, *id_args,
                        "merge", "--no-ff", "--no-edit", "--no-verify", "--no-gpg-sign",
                        "-m", msg, item["sha"],
                        check=False,
                    )
                    if proc.returncode != 0:
                        conflicts = _git(
                            tmp_wt, "diff", "--name-only", "--diff-filter=U", check=False
                        ).stdout.splitlines()
                        _git(tmp_wt, "merge", "--abort", check=False)
                        raise PersonalMainError(
                            f"merge conflict integrating {item['name']} ({item['sha'][:8]}) into {target}",
                            "conflict",
                            extra={
                                "branch": item["name"],
                                "sha": item["sha"],
                                "conflicts": conflicts,
                                "detail": (proc.stderr or proc.stdout).strip(),
                                "next_command": (
                                    f"git -C {shlex.quote(str(repo))} rebase {shlex.quote(base_ref)} "
                                    f"{shlex.quote(item['name'])}"
                                ),
                            },
                        )
                new_sha = _ref_sha(tmp_wt, "HEAD")
                if not new_sha:
                    raise PersonalMainError("failed to read rebuilt HEAD commit", "git")

        archived_tag = None
        if archive and previous_tip and previous_tip != new_sha:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            tag_name = f"archive/{resolved_user}/master/{stamp}-{previous_tip[:7]}"
            _git(repo, "tag", tag_name, previous_tip)
            archived_tag = tag_name

        if rebuilt:
            if holding_wt is not None:
                _git(holding_wt, *hooks_cfg, "checkout", "--detach", new_sha)
                try:
                    _git(repo, "update-ref", f"refs/heads/{target}", new_sha)
                    _git(holding_wt, *hooks_cfg, "checkout", target)
                except PersonalMainError:
                    _git(holding_wt, *hooks_cfg, "checkout", target, check=False)
                    raise
            else:
                _git(repo, "update-ref", f"refs/heads/{target}", new_sha)

        pushed = False
        if should_push and (rebuilt or remote_tip != new_sha):
            lease_spec = f"refs/heads/{target}:{remote_tip or ''}"
            _git(
                repo, *hooks_cfg, "push", "--no-verify",
                f"--force-with-lease={lease_spec}",
                "--", clean_remote, f"refs/heads/{target}:refs/heads/{target}",
            )
            pushed = True
            remote_tip = new_sha
    finally:
        if wt_added:
            _git(repo, *hooks_cfg, "worktree", "remove", "--force", str(tmp_wt), check=False)
        shutil.rmtree(tmp_dir, ignore_errors=True)

    verdict = "synced_and_pushed" if pushed else ("synced_local" if rebuilt else "up_to_date")
    return {
        "dry_run": False,
        "repo": str(repo),
        "branch": target,
        "remote": clean_remote if has_remote else None,
        "base": base_ref,
        "base_sha": base_sha,
        "previous_tip": previous_tip,
        "tip": new_sha,
        "remote_tip": remote_tip,
        "branches": selected,
        "subsumed_branches": subsumed,
        "rebuilt": rebuilt,
        "pushed": pushed,
        "push_disabled_reason": push_disabled_reason,
        "archived_tag": archived_tag,
        "verdict": verdict,
    }, warnings
