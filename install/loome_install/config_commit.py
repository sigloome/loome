"""config commit: put changed shared config files on a project repo's target branch.

    loome.py config commit --repo PROJECT --message MSG PATH... [--branch B] [--no-push]

Agents and scheduled jobs change a project's shared config (`.loome/config/...`) in a clone that
may sit on a feature branch with unrelated edits. This builds a commit straight from
`origin/<target>` with only the named files replaced (git plumbing and a temporary index), so the
checkout, its branch, its index and every other file are never touched, and pushes it; when the
push is rejected it re-fetches and rebuilds (the rebase), up to TRIES times. Never force-pushes.

Conflict rule: a path whose target version differs from ours, from the version this clone started
from (its blob at the merge-base of HEAD and the target) and from the version this tool last pushed
there (kept in refs/loome/config-pushed/<remote>/<target>, a commit whose tree holds those blobs)
stops with exit 3; so repeated runs from a feature branch do not conflict with themselves.
The remote is the target branch's configured one, else origin.
Exit codes: 0 committed or unchanged, 1 push failed, 2 invalid input, 3 conflict.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import sync
from .common import LoomeError, repo_root, user_scope

TRIES = 3
EXIT_PUSH_FAILED, EXIT_CONFLICT = 1, 3
DEFAULT_REMOTE = "origin"


def _git(repo: Path, *args: str, env: dict | None = None, check: bool = True):
    proc = subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null",
                           "-c", "core.fsmonitor=false", *args], capture_output=True, text=True,
                          env=env, stdin=subprocess.DEVNULL)
    if check and proc.returncode != 0:
        raise LoomeError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()[-300:]}")
    return proc


def _rel_paths(root: Path, paths: list[str]) -> list[str]:
    """Repo-relative POSIX paths of regular files under <root>/.loome/; refuse anything else."""
    out: list[str] = []
    for raw in paths:
        p = Path(raw)
        p = p if p.is_absolute() else root / p
        try:
            rel = Path(os.path.normpath(p)).relative_to(root)
        except ValueError:
            raise LoomeError(f"{raw}: outside the repo") from None
        if rel.parts[:1] != (".loome",) or len(rel.parts) < 2:
            raise LoomeError(f"{raw}: only files under .loome/ can be committed this way")
        cur = root
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                raise LoomeError(f"{raw}: {cur.relative_to(root)} is a symlink")
        if not cur.is_file():
            raise LoomeError(f"{raw}: not a file")
        if rel.as_posix() not in out:
            out.append(rel.as_posix())
    if not out:
        raise LoomeError("config commit needs at least one path")
    return out


def _remote(root: Path, branch: str | None) -> str:
    """The branch's configured remote, else origin."""
    if branch:
        p = _git(root, "config", f"branch.{branch}.remote", check=False)
        if p.returncode == 0 and p.stdout.strip() and p.stdout.strip() != ".":
            return p.stdout.strip()
    return DEFAULT_REMOTE


def _target(root: Path, remote: str, branch: str | None) -> str:
    if branch:
        return branch
    p = _git(root, "symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD", check=False)
    if p.returncode == 0 and p.stdout.strip().startswith(f"{remote}/"):
        return p.stdout.strip()[len(remote) + 1:]
    for name in ("main", "master"):
        if _git(root, "rev-parse", "--verify", "-q", f"refs/remotes/{remote}/{name}",
                check=False).returncode == 0:
            return name
    raise LoomeError(f"cannot tell the default branch of {remote}; pass --branch")


def _blob(root: Path, rev: str, rel: str) -> str | None:
    p = _git(root, "rev-parse", "-q", "--verify", f"{rev}:{rel}", check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def _build(root: Path, tip: str | None, files: dict[str, tuple[str, str]], message: str) -> str:
    """Commit on `tip` with each path's tree entry replaced; GIT_INDEX_FILE keeps the real index."""
    tmp = Path(tempfile.mkdtemp(prefix="loome-config-commit-"))
    try:
        env = {**os.environ, "GIT_INDEX_FILE": str(tmp / "index")}
        if not _git(root, "config", "user.email", check=False).stdout.strip():
            env.update(GIT_AUTHOR_NAME="loome", GIT_AUTHOR_EMAIL="loome@localhost",
                       GIT_COMMITTER_NAME="loome", GIT_COMMITTER_EMAIL="loome@localhost")
        if tip:
            _git(root, "read-tree", tip, env=env)
        for rel, (blob, mode) in files.items():
            _git(root, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{rel}", env=env)
        tree = _git(root, "write-tree", env=env).stdout.strip()
        parent = ["-p", tip] if tip else []
        return _git(root, "commit-tree", tree, *parent, "-m", message, env=env).stdout.strip()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _remember(root: Path, ref: str, last: str, files: dict[str, tuple[str, str]]) -> None:
    """Record the blobs we pushed (or found already there) per path, for the conflict rule."""
    _git(root, "update-ref", ref, _build(root, last or None, files, "loome config pushed"))


def _fast_forward(root: Path, target: str, new: str, mine: list[str]) -> str:
    """Move the checked-out target branch to `new` without disturbing local edits; returns a
    status word: "" (not on the target), "fast-forwarded", or why it was left alone."""
    head = _git(root, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip()
    if head != f"refs/heads/{target}":
        return ""
    if _git(root, "merge-base", "--is-ancestor", "HEAD", new, check=False).returncode != 0:
        return "local branch not updated (it has commits the target lacks)"
    old = _git(root, "rev-parse", "HEAD").stdout.strip()
    changed = [x for x in _git(root, "diff", "--name-only", "-z", old, new).stdout.split("\0") if x]
    dirty = {x[3:].split(" -> ")[-1] for x in
             _git(root, "status", "--porcelain", "--untracked-files=no").stdout.splitlines()}
    others = [c for c in changed if c not in mine]
    if any(c in dirty for c in others) or any(_blob(root, new, c) is None for c in others):
        return "local branch not updated (local edits overlap the incoming changes)"
    if _git(root, "update-ref", "-m", "loome config commit", f"refs/heads/{target}", new, old,
            check=False).returncode != 0:
        return "local branch not updated (it moved meanwhile)"
    # The branch moved; bring index and files in line for exactly the paths that changed.
    if others:
        _git(root, "checkout", new, "--", *others)
    mine_changed = [c for c in changed if c in mine]
    if mine_changed:
        _git(root, "reset", "-q", "--", *mine_changed)
    return "fast-forwarded"


def run(repo: Path, paths: list[str], message: str, branch: str | None, no_push: bool, out) -> int:
    root = repo_root(repo)
    rels = _rel_paths(root, paths)
    push = not no_push and sync.settings(user_scope().root)["push"]
    data: dict = {"repo": str(root), "paths": rels, "target": None, "commit": None,
                  "pushed": False, "tries": 0, "local_branch": ""}
    notes: list[str] = []
    blobs: dict[str, tuple[str, str]] = {}
    for rel in rels:
        f = root / rel
        blob = _git(root, "hash-object", "-w", "--path", rel, str(f)).stdout.strip()
        blobs[rel] = (blob, "100755" if os.access(f, os.X_OK) else "100644")

    def emit(ok: bool, code: int, error: str | None = None) -> int:
        if notes:
            data["notes"] = notes
        env: dict = {"ok": ok, "data": data}
        if error:
            env["error"] = {"message": error, "code": code}
        print(json.dumps(env, indent=2, ensure_ascii=False), file=out)
        return code

    for attempt in range(1, TRIES + 1):
        data["tries"] = attempt
        remote = _remote(root, branch)
        fetched = _git(root, "fetch", "-q", remote, check=False)
        target = data["target"] = _target(root, remote, branch)
        configured = _remote(root, target)
        if configured != remote:
            remote = configured
            fetched = _git(root, "fetch", "-q", remote, check=False)
        data["remote"] = remote
        if fetched.returncode != 0 and push:
            raise LoomeError(f"git fetch {remote} failed: {fetched.stderr.strip()[-200:]}")
        if fetched.returncode != 0:
            notes.append("fetch failed; built on the last known remote state")
        tip = _git(root, "rev-parse", "--verify", "-q", f"refs/remotes/{remote}/{target}",
                   check=False).stdout.strip()
        if not tip:
            raise LoomeError(f"{remote}/{target} does not exist")
        pushed_ref = f"refs/loome/config-pushed/{remote}/{target}"
        last = _git(root, "rev-parse", "--verify", "-q", pushed_ref, check=False).stdout.strip()
        base_rev = _git(root, "merge-base", "HEAD", tip, check=False).stdout.strip()
        changed: dict[str, tuple[str, str]] = {}
        conflicts: list[str] = []
        for rel, (blob, mode) in blobs.items():
            theirs = _blob(root, tip, rel)
            if theirs == blob:
                continue
            if (base_rev and theirs != _blob(root, base_rev, rel)
                    and not (last and theirs == _blob(root, last, rel))):
                conflicts.append(rel)
            changed[rel] = (blob, mode)
        if conflicts:
            data["conflicts"] = conflicts
            return emit(False, EXIT_CONFLICT,
                        f"{', '.join(conflicts)} changed on {remote}/{target} since this clone's "
                        "version and differs from ours; merge by hand")
        if not changed:
            data["commit"] = tip
            if push:
                _remember(root, pushed_ref, last, blobs)
            notes.append("unchanged")
            return emit(True, 0)
        new = data["commit"] = _build(root, tip, changed, message)
        if not push:
            _git(root, "update-ref", f"refs/loome/config-pending/{target}", new)
            notes.append(f"not pushed; commit kept at refs/loome/config-pending/{target}")
            return emit(True, 0)
        done = _git(root, "push", "-q", remote, f"{new}:refs/heads/{target}", check=False)
        if done.returncode == 0:
            data["pushed"] = True
            _git(root, "update-ref", f"refs/remotes/{remote}/{target}", new, check=False)
            _remember(root, pushed_ref, last, changed)
            data["local_branch"] = _fast_forward(root, target, new, list(changed))
            return emit(True, 0)
        data["push_error"] = done.stderr.strip()[-300:]
    return emit(False, EXIT_PUSH_FAILED, f"push to {data.get('remote')}/{data['target']} rejected {TRIES} times")
