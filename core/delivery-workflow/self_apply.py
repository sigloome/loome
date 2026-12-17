"""Apply a finished autopilot branch of loome's own repository (decisions D-4ba728c7, D-2d0de44c,
D-17137585).

When an autopilot run's repository is the loome source checkout, its branch is applied instead of
waiting for the owner's acceptance (H4): rebase onto `main` in a temporary worktree, run
`dev/check.sh --changed <main>` (must print PASS), have a fresh agent review exactly those commits
(apply_review.py, no must-fix item), fast-forward `main`, push `origin main`, then reinstall
(`install --user` from the checkout, `doctor`, `sync`), as AGENTS.md "Apply after merge" describes.
A host setting that is not loome's is kept and named in the result (`install`).
`main` must be checked out, clean and equal to `origin/main`, also after the check and after the
review. Safety-relevant paths (`SAFETY_PATHS`) do not stop a branch; the result names the changed ones
(`safety_paths`). Every failure returns a code and detail; the tick then opens H4 with that reason.
`delivery.py self-apply <branch>` runs the same path for a branch finished in a session (`for_command`).

Standard library only. Every command goes through `run`, so tests can replace it.
"""

from __future__ import annotations

import fnmatch
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

from apply_review import review as review_gate

CHECK_TIMEOUT = 1800
STEP_TIMEOUT = 600
PASS_LINE = "dev/check.sh: PASS"
BLOCKED = "install blocked; nothing was changed"  # the installer's word that a conflict stopped it unwritten
KEPT = "non-hook conflict left unchanged: "  # the installer's note for a host setting it does not own

# Paths (fnmatch, `*` also crosses `/`) whose change the result names, so the report can tell the owner.
SAFETY_PATHS = (
    "core/hooks/*",                    # hook scripts (secret_guard, rm_guard, commit_gate, ...) and pointers.json
    "core/formats/hooks-json/*",
    "adapters/*/hooks/*",              # git hooks (pre-commit, pre-push)
    "adapters/*/hook_bridge.py",       # host hook bridges
    "*permissions.json",               # permission rules and allowlists
    "*permissions.py",
    "core/environments/*",             # environment profiles: their permission rules
    "adapters/*/pointers.json",        # host settings pointers (hooks, sandbox, permission settings)
    "adapters/*/adapter.py",           # renders host settings
    "adapters/*/runner/*",             # sandbox and permission flags of agent runs
    "core/runner/port.py",             # the sandbox and restricted defaults of a run request
    "install/loome_install/pointers.py",   # writes hook entries and permission rules into host settings
    "install/loome_install/extensions.py",  # user hooks
    "install/loome_install/confmerge.py",  # merges permission rules and hook groups
    "install/loome_install/installer.py",
    "install/loome_install/migrate.py",
    "install/loome_install/posture.py",
    "install/loome_install/restore.py",    # merges permission policies into clones
    "install/loome_install/sync.py",       # writes pre-commit and pre-push hooks
    "*sandbox*",
    "*secret*",                        # secret handling (secrets.py, secret_guard.py, ...)
    "*credential*",
    "core/delivery-workflow/signals.py",  # sensitive-data detection (G1)
    "core/delivery-workflow/self_apply.py",  # this command
    "core/delivery-workflow/branch_push.py",  # pushes without a permission prompt
    "core/delivery-workflow/apply_review.py",  # the independent review gate
    "core/delivery-workflow/owner_decisions.py",  # what that review may take as the owner's word
    "adapters/*/transcripts/transcripts.py",  # tells who typed a message
    "core/delivery-workflow/data.py",  # reads the records for that review
    "core/store/*",
    "adapters/*/store/*",
    "core/delivery-workflow/acceptance.py",  # whether a person or loome accepts
    "dev/bench/arms/*",                # copies the owner's permission rules and reads secrets for bench arms
    "dev/check.sh",                    # the merge check itself
    "dev/run_tests.py",
)

Runner = Callable[[list[str], int], subprocess.CompletedProcess]


def _run(argv: list[str], timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(argv, 1, "", f"{type(exc).__name__}: {exc}")


def is_loome_checkout(path: str | Path) -> bool:
    """loome's own source checkout (the same test as install's `repos.is_loome_checkout`)."""
    p = Path(path)
    return (p / "install" / "loome.py").is_file() and (p / "core" / "router.md").is_file()


def safety_relevant(paths: list[str]) -> list[str]:
    """The changed paths that are safety-relevant."""
    return [p for p in paths if any(fnmatch.fnmatchcase(p, pat) for pat in SAFETY_PATHS)]


def _tail(proc: subprocess.CompletedProcess, n: int = 5) -> str:
    lines = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
    return " | ".join(lines[-n:])


def _checkout_problem(git: Callable[..., subprocess.CompletedProcess]) -> dict | None:
    """A failure unless `main` is checked out and clean. Untracked files count: install copies files
    from the directory, not from git."""
    head = git("symbolic-ref", "--short", "-q", "HEAD")
    if head.returncode != 0 or head.stdout.strip() != "main":
        return _fail("main_not_checked_out", "the loome checkout is not on main")
    status = git("status", "--porcelain")
    if status.returncode != 0 or status.stdout.strip():
        return _fail("main_dirty", "the loome checkout has uncommitted or untracked files")
    return None


class SelfApplyError(Exception):
    """`delivery.py self-apply` did not apply the branch; `code` and `extra` are those of `apply`."""

    def __init__(self, code: str, detail: str, **extra):
        super().__init__(detail)
        self.code, self.extra = code, extra


def _fail(code: str, detail: str = "", **extra) -> dict:
    return {"ok": False, "code": code, "detail": detail, **extra}


def install(repo: Path, installed: Path, run: Runner) -> dict:
    """Install and check. `{"ok": True}`, with `host_settings_kept` and `doctor_problems` when a host setting
    blocked the full install. `--hooks-only` then updates managed files, hooks and trust and leaves every
    other host entry alone, so `doctor_problems` names what is still missing, on every run. It stops by
    itself on a conflict in managed files, hooks or trust."""
    full = [sys.executable, str(repo / "install" / "loome.py"), "install", "--user"]
    doctor = [sys.executable, str(installed), "doctor"]

    def problems(proc: subprocess.CompletedProcess) -> set[str]:
        return {ln for ln in (proc.stdout or "").splitlines() if ln.startswith("PROBLEM")}

    proc = run(full, STEP_TIMEOUT)
    if proc.returncode == 0:
        checked = run(doctor, STEP_TIMEOUT)
        return {"ok": True} if checked.returncode == 0 else _fail("doctor_failed", _tail(checked))
    if proc.returncode != 1 or BLOCKED not in (proc.stdout or ""):  # a crash or timeout may have written
        return _fail("install_failed", _tail(proc))
    known = problems(run([*doctor, "--all"], STEP_TIMEOUT))
    proc = run([*full, "--hooks-only"], STEP_TIMEOUT)
    if proc.returncode != 0:
        return _fail("install_failed", _tail(proc))
    kept = [ln.split(KEPT, 1)[1].strip() for ln in (proc.stdout or "").splitlines() if KEPT in ln]
    if not kept:
        return _fail("install_failed", "the full install was blocked, but no kept host setting explains it")
    checked = run([*doctor, "--all"], STEP_TIMEOUT)
    found = problems(checked)
    notes = {"host_settings_kept": kept, "doctor_problems": sorted(found)}
    if found - known or (checked.returncode != 0 and not found):
        return _fail("doctor_failed", "\n".join(sorted(found - known)) or _tail(checked), **notes)
    return {"ok": True, **notes}


def apply(repo: str | Path, branch: str, *, run: Runner = _run, home: Path | None = None) -> dict:
    """Rebase, check, review, fast-forward, push and reinstall. `{"ok": True, "sha": ...}` or a failure
    (`code`, `detail`; `sha` once `main` moved; `review`, the kept verdict; `check`, the check's PASS line;
    `safety_paths`, the safety-relevant files it changes, from a clean review on;
    `branch_kept`, whether the local branch is still there). Nothing is forced; a failure leaves `main` as is
    unless the code says it was merged."""
    repo = Path(repo)
    home = home or Path.home()

    def git(*args: str, timeout: int = 60, cwd: Path = repo) -> subprocess.CompletedProcess:
        # Replace refs are ignored: the branch's tests could have made one in the shared repository.
        return run(["git", "--no-replace-objects", "-C", str(cwd), *args], timeout)

    def moved(base: str) -> dict | None:
        """A failure unless `main` and `origin/main` are still `base` and the checkout is clean."""
        fetched = git("fetch", "--quiet", "origin", "main", timeout=STEP_TIMEOUT)
        if fetched.returncode != 0:
            return _fail("fetch_failed", _tail(fetched))
        if {git("rev-parse", ref).stdout.strip() for ref in ("main", "FETCH_HEAD")} != {base}:
            return _fail("main_moved", "main or origin/main moved meanwhile; the branch needs a new check and review")
        return _checkout_problem(git)

    problem = _checkout_problem(git)
    if problem:
        return problem
    fetched = git("fetch", "--quiet", "origin", "main", timeout=STEP_TIMEOUT)
    if fetched.returncode != 0:
        return _fail("fetch_failed", _tail(fetched))
    base = git("rev-parse", "main").stdout.strip()
    if base != git("rev-parse", "FETCH_HEAD").stdout.strip():
        return _fail("main_not_synced", "main and origin/main differ; sync them first")
    tmp = Path(tempfile.mkdtemp(prefix="loome-self-apply-"))
    wt = tmp / "wt"
    try:
        added = git("worktree", "add", "--detach", str(wt), f"refs/heads/{branch}")
        if added.returncode != 0:
            return _fail("worktree_failed", _tail(added))
        tip = git("rev-parse", "HEAD", cwd=wt).stdout.strip()
        rebased = git("rebase", base, cwd=wt, timeout=300)
        if rebased.returncode != 0:
            git("rebase", "--abort", cwd=wt)
            return _fail("rebase_conflict", _tail(rebased))
        # Fixed before the branch's own tests run: what is reviewed and merged is this commit.
        sha = git("rev-parse", "HEAD", cwd=wt).stdout.strip()
        # No rename detection and NUL-separated: a moved or oddly named file is still named.
        changed = git("diff", "--name-only", "--no-renames", "--ignore-submodules=none", "-z", f"{base}..{sha}", cwd=wt)
        if changed.returncode != 0:
            return _fail("diff_failed", _tail(changed))
        safety = safety_relevant([p for p in changed.stdout.split("\0") if p])
        check = run(["sh", str(wt / "dev" / "check.sh"), "--changed", base], CHECK_TIMEOUT)
        if check.returncode != 0 or PASS_LINE not in (check.stdout or ""):
            return _fail("check_failed", _tail(check))
        problem = moved(base)  # again: the check can take long, and a stale branch is not worth a review
        if problem:
            return problem
        reviewed = review_gate(repo, base, sha)
        if reviewed.get("ok") is not True:
            return reviewed
        kept = {"review": reviewed["review"], "check": next(ln for ln in check.stdout.splitlines() if PASS_LINE in ln),
                "safety_paths": safety}
        problem = moved(base)  # and the review too: only what was reviewed, onto what it was reviewed against
        if problem:
            return {**problem, **kept}
        merged = git("merge", "--ff-only", sha)
        if merged.returncode != 0:
            return _fail("merge_failed", _tail(merged), **kept)
        if git("rev-parse", "main").stdout.strip() != sha:
            return _fail("merge_failed", "main did not move to the checked commit", **kept)
    finally:
        git("worktree", "remove", "--force", str(wt))
        shutil.rmtree(tmp, ignore_errors=True)
    # Merged as rebased commits, so the local ref is no longer needed, unless it gained commits meanwhile.
    # Git also keeps a branch that is checked out in a worktree.
    gone = git("rev-parse", f"refs/heads/{branch}").stdout.strip() == tip and git("branch", "-D", branch).returncode == 0
    kept["branch_kept"] = not gone
    pushed = git("push", "origin", f"{sha}:refs/heads/main", timeout=STEP_TIMEOUT)  # only what was reviewed
    if pushed.returncode != 0:
        return _fail("push_failed", _tail(pushed), sha=sha, **kept)
    installed = home / ".loome" / "install" / "loome.py"
    done = install(repo, installed, run)
    if not done.pop("ok"):
        return _fail(done.pop("code"), done.pop("detail"), sha=sha, **done, **kept)
    kept.update(done)
    synced = run([sys.executable, str(installed), "sync"], STEP_TIMEOUT)
    if synced.returncode != 0:
        return _fail("sync_failed", _tail(synced), sha=sha, **kept)
    return {"ok": True, "sha": sha, **kept}


def for_tick(repo: str, branch: str) -> dict | None:
    """The tick's hook: None when `repo` is not loome's own checkout (the owner accepts it, H4)."""
    return apply(repo, branch) if is_loome_checkout(repo) else None


def for_command(repo: Path | None, branch: str) -> dict:
    """`delivery.py self-apply <branch>`. `repo` is the checkout the install was made from, never an
    argument: the command runs without asking, so nothing on its command line may name another repository."""
    if repo is None or not is_loome_checkout(repo):
        raise SelfApplyError("no_checkout", "this install records no loome source checkout on this machine")
    known = _run(["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], 60)
    if branch == "main" or known.returncode != 0:
        raise SelfApplyError("usage", f"{branch!r} is not a local branch of {repo} to merge into main")
    os.chdir(Path.home())  # `doctor` and the state root choose their install from the directory
    try:
        out = apply(repo, branch)
    except Exception as exc:  # noqa: BLE001 - the caller gets a code, as in the tick
        raise SelfApplyError("apply_error", f"{type(exc).__name__}: {exc}") from exc
    if not out["ok"]:
        raise SelfApplyError(out["code"], out["detail"],
                             **{k: v for k, v in out.items() if k not in ("ok", "code", "detail")})
    return {k: v for k, v in out.items() if k != "ok"}
