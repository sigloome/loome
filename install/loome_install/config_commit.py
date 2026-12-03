"""config commit: put changed shared config files on a project repo's target branch.

    loome.py config commit --repo PROJECT --message MSG PATH... [--branch B] [--no-push] [--dry-run]

When the project's config lives in the central place (`.loome/projects/<slug>/config/` on the
default branch), a given `.loome/config/X` path is committed there instead (see projectcfg).

Agents and scheduled jobs change a project's shared config (`.loome/config/...`) in a clone that
may sit on a feature branch with unrelated edits. This builds a commit straight from
`<remote>/<target>` with only the named files replaced (git plumbing and a temporary index), so
the checkout, its branch, its index and every other file are never touched, and pushes it; when
the push loses a race (non-fast-forward) it re-fetches and rebuilds (the rebase), up to TRIES
times. Never force-pushes. Permission, protection and auth rejections are not retried.

Only regular, not git-ignored, non-LFS files under `.loome/config/` are taken, with the target's
own letter case. Git hooks are skipped (core.hooksPath=/dev/null): this commits machine-made
config, not a person's work, and a repo's hooks could block or rewrite it unattended.

Conflict rule: a path whose target version differs from ours, from the version this clone started
from (its blob at the merge-base of HEAD and the target; absent when there is no merge-base) and
from the version this tool last pushed there (kept in refs/loome/config-pushed/<worktree>/<remote>/<target>,
a commit whose tree holds those blobs) stops with exit 3; so repeated runs from a feature branch
do not conflict with themselves. The remote is the target branch's configured one, else origin.

Exit codes: 0 done, unchanged or dry run (a problem after a successful push, such as the local
fast-forward, is a note, not a failure), 1 push failed, 2 invalid input (nothing changed),
3 conflict: needs the user (the output names the next command).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import projectcfg, sync
from .common import LoomeError, repo_root, user_scope

TRIES = 3
EXIT_PUSH_FAILED, EXIT_CONFLICT = 1, 3
DEFAULT_REMOTE = "origin"
CONFIG_DIR = (".loome", "config")
# Caller git environment that would redirect our plumbing to another repo or index.
STRIP_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
             "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_PREFIX")
class InvalidInput(LoomeError):
    """Bad arguments: nothing was tried (exit 2)."""


RETRYABLE = ("non-fast-forward", "fetch first", "failed to update ref", "cannot lock ref",
             "stale info")


def _git(repo: Path, *args: str, env: dict | None = None, check: bool = True):
    full = {k: v for k, v in os.environ.items() if k not in STRIP_ENV}
    full.update(env or {})
    proc = subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null",
                           "-c", "core.fsmonitor=false", *args], capture_output=True, text=True,
                          env=full, stdin=subprocess.DEVNULL)
    if check and proc.returncode != 0:
        raise LoomeError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()[-300:]}")
    return proc


def _central_config(root: Path):
    """The project's config in the central place (a projectcfg.ProjectConfig), when it has one."""
    found = projectcfg.project_config(root, user_scope().root, mapped=False)
    return found if found is not None and found.central else None


def _legacy_inner(root: Path, p: Path) -> Path | None:
    try:
        return p.relative_to(root / CONFIG_DIR[0] / CONFIG_DIR[1])
    except ValueError:
        return None


def _rel_paths(root: Path, paths: list[str], central=None):
    """(target paths, sources, legacy): repo-relative POSIX paths of regular, unignored, non-LFS files
    under <root>/.loome/config/.

    With the project's config in the central place (`central`, a ProjectConfig) a path given as
    `.loome/config/X`, as the file in the central worktree, or as the repo-relative
    `.loome/projects/<slug>/config/X` is committed to `.loome/projects/<slug>/config/X`. `sources`
    maps each target path to the file whose content is committed (the checkout's `.loome/config/X`
    when it exists, else the central worktree's) and `legacy` to its former `.loome/config/X` path;
    both are empty without a central place."""
    out: list[str] = []
    sources: dict[str, Path] = {}
    legacy: dict[str, str] = {}
    for raw in paths:
        p = Path(raw)
        p = Path(os.path.normpath(p if p.is_absolute() else root / p))
        if central is None:
            try:
                rel = p.relative_to(root)
            except ValueError:
                raise LoomeError(f"{raw}: outside the repo") from None
            if rel.parts[:2] != CONFIG_DIR or len(rel.parts) < 3:
                raise LoomeError(f"{raw}: only files under .loome/config/ can be committed this way")
            base, walk, check = root, rel, rel.as_posix()
        else:
            cdir = central.config_dir
            crel = Path(".loome") / "projects" / central.slug / "config"
            inner = None
            for prefix in (cdir, root / crel):
                try:
                    inner = p.relative_to(prefix)
                    src = cdir / inner
                    break
                except ValueError:
                    continue
            if inner is None:
                inner = _legacy_inner(root, p)
                if inner is None:
                    raise LoomeError(f"{raw}: only files under .loome/config/ can be committed this way")
                src = p if p.exists() else cdir / inner
            if not inner.parts:
                raise LoomeError(f"{raw}: not a file")
            rel = crel / inner
            sources[rel.as_posix()] = src
            legacy[rel.as_posix()] = (Path(CONFIG_DIR[0]) / CONFIG_DIR[1] / inner).as_posix()
            base = cdir.parents[3] if cdir in src.parents else root
            walk = src.relative_to(base)
            check = walk.as_posix()
        cur = base
        for part in walk.parts:
            cur = cur / part
            if cur.is_symlink():
                raise LoomeError(f"{raw}: {cur.relative_to(base)} is a symlink")
        if not cur.is_file():
            raise LoomeError(f"{raw}: not a file")
        if _git(base, "check-ignore", "-q", "--", check, check=False).returncode == 0:
            raise LoomeError(f"{raw}: git-ignored; ignored files never go to the remote")
        if "lfs" in _git(base, "check-attr", "filter", "--", check, check=False).stdout:
            raise LoomeError(f"{raw}: tracked by Git LFS, which this command does not handle")
        if rel.as_posix() not in out:
            out.append(rel.as_posix())
    if not out:
        raise LoomeError("config commit needs at least one path")
    return out, sources, legacy


def _case_clash(root: Path, tip: str, rel: str) -> None:
    """Refuse a path that differs from the target's only in letter case (it would become a
    duplicate tree entry when the disk is case-insensitive)."""
    parts = rel.split("/")
    for i, part in enumerate(parts):
        args = ["ls-tree", "--name-only", "-z", tip]
        if i:
            args += ["--", "/".join(parts[:i]) + "/"]
        names = {x.rsplit("/", 1)[-1] for x in _git(root, *args).stdout.split("\0") if x}
        twins = sorted(n for n in names if n.lower() == part.lower())
        if part not in names and twins:
            raise InvalidInput(f"{rel}: differs only in letter case from {twins[0]!r} on the "
                             "target; use the target's spelling")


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


def _has_change(root: Path, base: str | None, ours: str, theirs: str | None) -> bool:
    """Whether our version already contains the target's change since `base`: a 3-way merge of
    base/ours/theirs is clean and equals ours (so committing ours loses nothing of the target's)."""
    if not base or not theirs:
        return False
    tmp = Path(tempfile.mkdtemp(prefix="loome-config-merge-"))
    try:
        names = {}
        for name, blob in (("ours", ours), ("base", base), ("theirs", theirs)):
            p = subprocess.run(["git", "-C", str(root), "cat-file", "blob", blob], capture_output=True,
                               stdin=subprocess.DEVNULL)
            if p.returncode != 0:
                return False
            (tmp / name).write_bytes(p.stdout)
            names[name] = str(tmp / name)
        m = subprocess.run(["git", "merge-file", "-p", names["ours"], names["base"], names["theirs"]],
                           capture_output=True, stdin=subprocess.DEVNULL)
        return m.returncode == 0 and m.stdout == (tmp / "ours").read_bytes()
    except OSError:
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _build(root: Path, tip: str | None, files: dict[str, tuple[str, str]], message: str) -> str:
    """Commit on `tip` with each path's tree entry replaced; GIT_INDEX_FILE keeps the real index."""
    tmp = Path(tempfile.mkdtemp(prefix="loome-config-commit-"))
    try:
        env = {"GIT_INDEX_FILE": str(tmp / "index")}
        # Unattended: a missing identity falls back, and signing never prompts.
        for key, fallback in (("name", "loome"), ("email", "loome@localhost")):
            if not _git(root, "config", f"user.{key}", check=False).stdout.strip():
                env.update({f"GIT_AUTHOR_{key.upper()}": fallback,
                            f"GIT_COMMITTER_{key.upper()}": fallback})
        if tip:
            _git(root, "read-tree", tip, env=env)
        for rel, (blob, mode) in files.items():
            _git(root, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{rel}", env=env)
        tree = _git(root, "write-tree", env=env).stdout.strip()
        parent = ["-p", tip] if tip else []
        return _git(root, "commit-tree", "--no-gpg-sign", tree, *parent, "-m", message,
                    env=env).stdout.strip()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _remember(root: Path, ref: str, last: str, files: dict[str, tuple[str, str]]) -> None:
    """Record the blobs we pushed (or found already there) per path, for the conflict rule."""
    new = _build(root, last or None, files, "loome config pushed")
    _git(root, "update-ref", ref, new, last)  # the old value (empty: must not exist) guards races


def _dirty_paths(root: Path) -> set[str]:
    """Every path with local changes, staged, unstaged or untracked (NUL-separated: exact names)."""
    toks = _git(root, "status", "--porcelain", "-z", "--untracked-files=all").stdout.split("\0")
    out: set[str] = set()
    i = 0
    while i < len(toks):
        tok = toks[i]
        i += 1
        if len(tok) < 4:
            continue
        out.add(tok[3:])
        if (tok[0] in "RC" or tok[1] in "RC") and i < len(toks):  # a rename or copy lists its source next
            out.add(toks[i])
            i += 1
    return out


def _fast_forward(root: Path, target: str, new: str, mine: dict[str, tuple[str, str]]) -> str:
    """Move the checked-out target branch to `new` without disturbing local edits; returns a
    status word: "" (not on the target), "fast-forwarded", or why it was left alone. Files are
    updated before the branch moves, and put back if the move fails."""
    head = _git(root, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip()
    if head != f"refs/heads/{target}":
        return ""
    if _git(root, "merge-base", "--is-ancestor", "HEAD", new, check=False).returncode != 0:
        return "local branch not updated (it has commits the target lacks)"
    old = _git(root, "rev-parse", "HEAD").stdout.strip()
    changed = [x for x in _git(root, "diff", "--name-only", "-z", old, new).stdout.split("\0") if x]
    dirty = _dirty_paths(root)
    others = [c for c in changed if c not in mine]
    # A file at an incoming path that HEAD does not track (untracked or git-ignored) would be
    # overwritten by the checkout below.
    clobbers = [c for c in others if _blob(root, old, c) is None and os.path.lexists(root / c)]
    if (any(c in dirty for c in others) or clobbers
            or any(_blob(root, new, c) is None for c in others)):
        return "local branch not updated (local edits or untracked files overlap the incoming changes)"
    if others:
        _git(root, "checkout", new, "--", *others)
    moved = _git(root, "update-ref", "-m", "loome config commit", f"refs/heads/{target}", new, old,
                 check=False)
    if moved.returncode != 0:
        if others:
            _git(root, "checkout", old, "--", *others)
        return "local branch not updated (it moved meanwhile)"
    # Our paths: index follows the branch, unless the user staged other content there.
    mine_changed = []
    for c in changed:
        if c not in mine:
            continue
        staged = _git(root, "ls-files", "-s", "-z", "--", c).stdout.split()
        if not staged or staged[1] in (_blob(root, old, c), mine[c][0]):
            mine_changed.append(c)
    if mine_changed:
        _git(root, "reset", "-q", "--", *mine_changed)
    return "fast-forwarded"


def _rerun(root: Path, paths: list[str], message: str, branch: str | None) -> str:
    cmd = ["python3", str(Path(__file__).resolve().parents[1] / "loome.py"), "config", "commit",
           "--repo", str(root), "--message", message, *paths]
    if branch:
        cmd += ["--branch", branch]
    return shlex.join(cmd)


def run(repo: Path, paths: list[str], message: str, branch: str | None, no_push: bool, out,
        dry_run: bool = False) -> int:
    for var in STRIP_ENV:  # the caller's git environment must not redirect any of our git calls
        os.environ.pop(var, None)
    root = repo_root(repo)
    central = _central_config(root)
    rels, sources, legacy = _rel_paths(root, paths, central)
    fixed = central_wt = None
    if central is not None:
        # The central config lives on the central worktree's upstream branch only.
        central_wt = central.config_dir.parents[3]
        up = sync.upstream(central_wt)
        if not up or "/" not in up:
            raise LoomeError(f"the central worktree {central_wt} has no upstream branch")
        fixed = tuple(up.split("/", 1))
        if branch and branch != fixed[1]:
            raise InvalidInput(f"--branch {branch}: this project's config lives on {up} (the central "
                               "place); it cannot be committed to another branch")
    push = not no_push and sync.settings(user_scope().root)["push"]
    data: dict = {"repo": str(root), "paths": rels, "target": None, "commit": None,
                  "pushed": False, "tries": 0, "local_branch": ""}
    if dry_run:
        data["dry_run"] = True
    notes: list[str] = []

    def emit(ok: bool, code: int, error: str | None = None, nxt: str | None = None) -> int:
        if notes:
            data["notes"] = notes
        if nxt:
            data["next"] = nxt
        env: dict = {"ok": ok, "data": data}
        if error:
            env["error"] = {"message": error, "code": code}
        print(json.dumps(env, indent=2, ensure_ascii=False), file=out)
        return code

    try:
        return _run(root, rels, message, branch, push, dry_run, data, notes, emit, sources, legacy,
                    fixed, central_wt)
    except InvalidInput:
        raise
    except (LoomeError, OSError) as exc:  # runtime trouble (remote, git, disk): not bad input
        return emit(False, EXIT_PUSH_FAILED, str(exc),
                    f"fix the problem named above, then rerun `{_rerun(root, rels, message, branch)}`")


def _mode(root: Path, tip: str, rel: str) -> str:
    """The file mode: the target's if it has the path, else the index's, else plain."""
    for args in (("ls-tree", tip, "--", rel), ("ls-files", "-s", "--", rel)):
        fields = _git(root, *args, check=False).stdout.split()
        if fields and fields[0] in ("100644", "100755"):
            return fields[0]
    return "100644"


def _ff_central(central_wt: Path, remote: str, target: str, notes: list) -> None:
    """Bring the central worktree (which this machine reads the config from) to the pushed commit,
    unless it has local changes or an operation in progress."""
    try:
        if sync._busy(central_wt) or _git(central_wt, "status", "--porcelain", check=False).stdout.strip():
            notes.append(f"central worktree {central_wt} not updated (busy or has local changes); "
                         "`loome sync` brings it up to date")
            return
        moved = _git(central_wt, "merge", "--ff-only", "-q", f"refs/remotes/{remote}/{target}", check=False)
        if moved.returncode != 0:
            notes.append(f"central worktree {central_wt} not fast-forwarded; `loome sync` brings it up to date")
    except Exception as exc:  # noqa: BLE001 - the push is done; only a note
        notes.append(f"warning: central worktree not updated: {exc}")


def _run(root, rels, message, branch, push, dry_run, data, notes, emit, sources=None, legacy=None,
         fixed=None, central_wt=None) -> int:
    sources, legacy = sources or {}, legacy or {}
    blobs: dict[str, str] = {}
    for rel in rels:
        write = [] if dry_run else ["-w"]
        blobs[rel] = _git(root, "hash-object", *write, "--path", rel,
                          str(sources.get(rel, root / rel))).stdout.strip()
    # Worktrees of one clone share refs/loome, so the record is kept per worktree.
    gitdir = _git(root, "rev-parse", "--absolute-git-dir").stdout.strip()
    wt = hashlib.sha1(gitdir.encode()).hexdigest()[:12]

    with contextlib.ExitStack() as stack:
        try:  # one config commit at a time on this machine, with sync's own lock
            stack.enter_context(sync.sync_lock(user_scope()))
        except Exception:  # noqa: BLE001 - no usable state root: go on unlocked
            pass
        for attempt in range(1, TRIES + 1):
            data["tries"] = attempt
            if fixed:
                remote, target = fixed
                data["target"] = target
                fetched = None if dry_run else _git(root, "fetch", "-q", remote, check=False)
            else:
                remote = _remote(root, branch)
                fetched = None if dry_run else _git(root, "fetch", "-q", remote, check=False)
                target = data["target"] = _target(root, remote, branch)
                configured = _remote(root, target)
                if configured != remote:
                    remote = configured
                    fetched = None if dry_run else _git(root, "fetch", "-q", remote, check=False)
            data["remote"] = remote
            if fetched is not None and fetched.returncode != 0 and push:
                raise LoomeError(f"git fetch {remote} failed: {fetched.stderr.strip()[-200:]}")
            if dry_run:
                notes.append("dry run: based on the last fetched state, nothing written")
            elif fetched is not None and fetched.returncode != 0:
                notes.append("fetch failed; built on the last known remote state")
            tip = _git(root, "rev-parse", "--verify", "-q", f"refs/remotes/{remote}/{target}",
                       check=False).stdout.strip()
            if not tip:
                raise LoomeError(f"{remote}/{target} does not exist")
            for rel in rels:
                _case_clash(root, tip, rel)
            pushed_ref = f"refs/loome/config-pushed/{wt}/{remote}/{target}"
            last = _git(root, "rev-parse", "--verify", "-q", pushed_ref, check=False).stdout.strip()
            base_rev = _git(root, "merge-base", "HEAD", tip, check=False).stdout.strip()
            changed: dict[str, tuple[str, str]] = {}
            same: dict[str, tuple[str, str]] = {}
            conflicts: list[str] = []
            for rel, blob in blobs.items():
                theirs = _blob(root, tip, rel)
                if theirs == blob:
                    same[rel] = (blob, _mode(root, tip, rel))
                    continue
                started = _blob(root, base_rev, rel) if base_rev else None
                if started is None and base_rev and rel in legacy:
                    started = _blob(root, base_rev, legacy[rel])  # a branch from before the move
                    if _has_change(root, started, blob, theirs):
                        changed[rel] = (blob, _mode(root, tip, rel))  # the user merged the target in
                        continue
                if blob == started:
                    continue  # we did not change it; the target's newer version stays
                if theirs != started and not (last and theirs == _blob(root, last, rel)):
                    conflicts.append(rel)
                changed[rel] = (blob, _mode(root, tip, rel))
            if conflicts:
                data["conflicts"] = conflicts
                look = shlex.join(["git", "-C", str(root), "diff", f"{remote}/{target}", "--",
                                   *conflicts])
                return emit(False, EXIT_CONFLICT,
                            f"{', '.join(conflicts)} changed on {remote}/{target} since this "
                            "clone's version and differs from ours",
                            f"see the difference with `{look}`, merge the target's change into the "
                            f"working file, then rerun `{_rerun(root, rels, message, branch)}`")
            if not changed:
                data["commit"] = tip
                if push and not dry_run and same:
                    try:
                        _remember(root, pushed_ref, last, same)
                    except Exception as exc:  # noqa: BLE001
                        notes.append(f"warning: could not record the pushed versions: {exc}")
                notes.append("unchanged")
                return emit(True, 0)
            data["would_commit"] = True
            if dry_run:
                return emit(True, 0)
            new = data["commit"] = _build(root, tip, changed, message)
            if not push:
                _git(root, "update-ref", f"refs/loome/config-pending/{target}", new)
                notes.append(f"not pushed; commit kept at refs/loome/config-pending/{target}")
                return emit(True, 0)
            done = _git(root, "push", "-q", remote, f"{new}:refs/heads/{target}", check=False)
            if done.returncode == 0:
                data["pushed"] = True
                # The push is done; what follows reports problems as notes, never as failure.
                try:
                    _git(root, "update-ref", f"refs/remotes/{remote}/{target}", new, check=False)
                    _remember(root, pushed_ref, last, changed)
                except Exception as exc:  # noqa: BLE001
                    notes.append(f"warning: could not record the pushed versions: {exc}")
                if central_wt is not None:
                    _ff_central(central_wt, remote, target, notes)
                try:
                    data["local_branch"] = _fast_forward(root, target, new, changed)
                except Exception as exc:  # noqa: BLE001
                    data["local_branch"] = "local branch not updated"
                    notes.append(f"warning: local fast-forward failed: {exc}")
                return emit(True, 0)
            err = done.stderr.strip()
            data["push_error"] = err[-300:]
            if not any(m in err for m in RETRYABLE):
                break
        return emit(False, EXIT_PUSH_FAILED,
                    f"push to {data.get('remote')}/{data['target']} failed after "
                    f"{data['tries']} {'try' if data['tries'] == 1 else 'tries'}",
                    "fix the push problem named in push_error (access, branch protection), then "
                    f"rerun `{_rerun(root, rels, message, branch)}`")
