"""Apply a finished autopilot branch of loome's own repository (decisions D-4ba728c7, D-2d0de44c,
D-17137585).

When an autopilot run's repository is the loome source checkout with `auto_accept` enabled in its
repository config (`delivery.repositories.<repo>.auto_accept`), its branch is applied instead of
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

import contextlib
import datetime as dt
import fcntl
import fnmatch
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

from apply_review import review as review_gate

CHECK_TIMEOUT = 3600
CHECK_TIMEOUT_MAX = 7200
CHECK_SIGTERM_GRACE = 10.0
DEFAULT_CHECK_TEST_JOBS = "4"
STEP_TIMEOUT = 600
NET_RETRIES = 3
NET_BACKOFF_S = (2.0, 4.0)
PASS_LINE = "dev/check.sh: PASS"
BLOCKED = "install blocked; nothing was changed"  # the installer's word that a conflict stopped it unwritten
KEPT = "non-hook conflict left unchanged: "  # the installer's note for a host setting it does not own
ORIGINS = ("accepted", "self-proposed")
ROLLBACK_PREFIX = "refs/loome/rollback/"
_ROLLBACK_REF_RE = re.compile(r"^refs/loome/rollback/[A-Za-z0-9._-]+$")
BENCH_GRADER_PATHS = ("dev/bench/*", "core/bench/*")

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
    "core/delivery-workflow/evolve.py",  # self-evolution engine & Pareto/tier governor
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


def self_proposed_blocked_paths(paths: list[str]) -> list[str]:
    """Paths that a self-proposed branch may never auto-apply (SAFETY_PATHS + benchmark graders)."""
    patterns = (*SAFETY_PATHS, *BENCH_GRADER_PATHS)
    return [p for p in paths if any(fnmatch.fnmatchcase(p, pat) for pat in patterns)]


_NON_TRANSIENT_GIT_ERRORS = (
    "non-fast-forward",
    "fetch first",
    "rejected",
    "authentication failed",
    "permission denied",
    "permission to ",
    "not allowed to push",
    "access denied",
    "host key verification failed",
    "repository not found",
    "does not appear to be a git repository",
    "couldn't find remote ref",
    "does not match any",
    "returned error: 401",
    "returned error: 403",
    "ssl certificate problem",
    "certificate verify failed",
)
_TRANSIENT_GIT_ERRORS = (
    "connection closed",
    "connection reset",
    "connection refused",
    "timed out",
    "timeout",
    "temporary failure",
    "broken pipe",
    "the remote end hung up unexpectedly",
    "kex_exchange_identification",
    "could not resolve host",
    "network is unreachable",
    "early eof",
    "unexpected eof",
    "eof occurred in violation of protocol",
    "ssl_error_syscall",
    "tls handshake",
    "gnutls_handshake() failed",
    "ssl_read",
)
_TRANSIENT_HTTP_STATUS_RE = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?\s+|returned error:\s*)(?:502|503|504)\b",
    re.IGNORECASE,
)


def _is_transient_git_error(proc: subprocess.CompletedProcess) -> bool:
    """Return True when git failed due to a transient transport or network error."""
    text = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
    if any(tok in text for tok in _NON_TRANSIENT_GIT_ERRORS):
        return False
    return any(tok in text for tok in _TRANSIENT_GIT_ERRORS) or bool(_TRANSIENT_HTTP_STATUS_RE.search(text))


def _tail(proc: subprocess.CompletedProcess, n: int = 5) -> str:
    lines = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
    return " | ".join(lines[-n:])


def _tail_text(text: str, max_lines: int = 30, max_chars: int = 2500) -> str:
    """Return up to the last `max_lines` lines (capped at `max_chars`) of output."""
    lines = text.strip().splitlines()
    if not lines:
        return ""
    tail = "\n".join(lines[-max_lines:])
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail


def _effective_state_root(state_root: Path | None = None) -> Path | None:
    if state_root is not None:
        return state_root
    env_sr = (os.environ.get("LOOME_STATE_ROOT") or "").strip()
    if env_sr:
        return Path(env_sr)
    try:
        import config as cfg_mod
        return cfg_mod.state_root()
    except Exception:
        return None


def _resolve_check_timeout(
    repo: Path,
    state_root: Path | None = None,
    explicit: int | None = None,
    *,
    repo_name: str | None = None,
) -> int:
    """Resolve the check timeout (seconds) for `dev/check.sh`.

    Priority: explicit positive int -> LOOME_SELF_APPLY_CHECK_TIMEOUT env ->
    project config `self_apply.check_timeout_s` -> CHECK_TIMEOUT (3600).
    When not explicitly pinned by `explicit` or env, scales up to `1.5x` of
    `full_suite_batch` `effective_duration_s` (capped at 7200s) if larger.
    """
    if isinstance(explicit, int) and not isinstance(explicit, bool) and explicit > 0:
        return explicit
    env_raw = (os.environ.get("LOOME_SELF_APPLY_CHECK_TIMEOUT") or "").strip()
    if env_raw:
        try:
            env_val = int(env_raw)
        except ValueError:
            env_val = 0
        if env_val > 0:
            return env_val

    base_timeout = CHECK_TIMEOUT
    try:
        import config as cfg_mod
        cfg_val = cfg_mod.resolve_self_apply_check_timeout(repo)
        if isinstance(cfg_val, int) and not isinstance(cfg_val, bool) and cfg_val > 0:
            base_timeout = cfg_val
    except Exception:
        pass

    effective_sr = _effective_state_root(state_root)
    if effective_sr is not None:
        try:
            import full_suite_batch
            logical_repo = repo_name or ("loome" if is_loome_checkout(repo) else repo.name)
            st = full_suite_batch.load_state(effective_sr, logical_repo)
            eff = st.get("effective_duration_s")
            if isinstance(eff, (int, float)) and not isinstance(eff, bool) and eff > 0:
                scaled = min(CHECK_TIMEOUT_MAX, int(eff * 1.5))
                if scaled > base_timeout:
                    return scaled
        except Exception:
            pass
    return base_timeout


_MAX_CHECK_LOG_BYTES = 256 * 1024


def _run_check(
    argv: list[str],
    timeout: int,
    cwd: Path | None = None,
    *,
    grace_s: float = CHECK_SIGTERM_GRACE,
) -> tuple[int, str, bool]:
    """Run a check command in its own process group, sending SIGTERM first on timeout.

    Returns `(returncode, combined_output, timed_out)`.
    """
    fd, tmp_name = tempfile.mkstemp(prefix="loome-check-run-", suffix=".log")
    tmp_path = Path(tmp_name)
    timed_out = False
    rc = 1

    def _kill_pgid(p: subprocess.Popen) -> None:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            p.terminate()
        try:
            p.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                p.kill()
            p.wait()

    try:
        with os.fdopen(fd, "wb") as log_fh:
            check_env = os.environ.copy()
            if not check_env.get("LOOME_TEST_JOBS", "").strip():
                check_env["LOOME_TEST_JOBS"] = DEFAULT_CHECK_TEST_JOBS
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd) if cwd is not None else None,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                env=check_env,
                start_new_session=True,
            )
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_pgid(proc)
            rc = proc.returncode if proc.returncode is not None else 1
        except BaseException:
            if proc.poll() is None:
                _kill_pgid(proc)
            raise
    except OSError as exc:
        return 1, f"{type(exc).__name__}: {exc}", False
    finally:
        try:
            with tmp_path.open("rb") as rf:
                rf.seek(0, os.SEEK_END)
                size = rf.tell()
                if size > _MAX_CHECK_LOG_BYTES:
                    rf.seek(size - _MAX_CHECK_LOG_BYTES, os.SEEK_SET)
                else:
                    rf.seek(0, os.SEEK_SET)
                output = rf.read().decode("utf-8", errors="replace")
        except OSError:
            output = ""
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    return rc, output, timed_out


def _execute_check(
    wt: Path,
    base_sha: str,
    check_timeout: int,
    run: Runner,
    **kept,
) -> tuple[str | None, dict | None]:
    """Run `dev/check.sh --changed <base_sha>` and return `(pass_line, None)` or `(None, failure)`."""
    argv = ["sh", str(wt / "dev" / "check.sh"), "--changed", base_sha]
    if run is _run:
        rc, output, timed_out = _run_check(argv, check_timeout, cwd=wt)
    else:
        proc = run(argv, check_timeout)
        output = (proc.stdout or "") + (proc.stderr or "")
        timed_out = (proc.returncode == 124) or ("TimeoutExpired" in (proc.stderr or ""))
        rc = proc.returncode
    if timed_out:
        tail = _tail_text(output)
        detail = f"check timed out after {check_timeout}s" + (f"\n{tail}" if tail else "")
        return None, _fail("check_timeout", detail, timeout_s=check_timeout, **kept)
    if rc != 0 or PASS_LINE not in output:
        return None, _fail("check_failed", _tail_text(output), **kept)
    check_line = next(ln for ln in output.splitlines() if PASS_LINE in ln)
    return check_line, None


def _abort_rebase_and_fail(
    git: Callable[..., subprocess.CompletedProcess],
    wt: Path,
    base_sha: str,
    rebased: subprocess.CompletedProcess,
    **extra,
) -> dict:
    """Capture conflicted files and REBASE_HEAD before aborting, then return `rebase_conflict`."""
    diff_u = git("diff", "--name-only", "--diff-filter=U", cwd=wt)
    conflicted_files = sorted({ln.strip() for ln in (diff_u.stdout or "").splitlines() if ln.strip()})
    rebase_head = git("log", "-1", "--oneline", "REBASE_HEAD", cwd=wt)
    rebase_commit = rebase_head.stdout.strip() if rebase_head.returncode == 0 and rebase_head.stdout.strip() else None
    git("rebase", "--abort", cwd=wt)
    parts = [f"rebase onto {base_sha[:12]} conflicted"]
    if conflicted_files:
        parts.append(f"files: {', '.join(conflicted_files)}")
    if rebase_commit:
        parts.append(f"commit: {rebase_commit}")
    if not conflicted_files and not rebase_commit:
        tail = _tail(rebased)
        if tail:
            parts.append(tail)
    return _fail(
        "rebase_conflict",
        "; ".join(parts),
        conflicted_files=conflicted_files,
        base_sha=base_sha,
        rebase_commit=rebase_commit,
        **extra,
    )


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


@contextlib.contextmanager
def _optional_lock(lock_path: Path | None):
    """Acquire an exclusive flock on `lock_path` when provided."""
    if lock_path is None:
        yield
        return
    if lock_path.parent.is_symlink():
        raise OSError(f"refusing symlinked lock parent dir: {lock_path.parent}")
    if lock_path.is_symlink():
        raise OSError(f"refusing symlinked lock file: {lock_path}")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(
        str(lock_path),
        os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def apply(repo: str | Path, branch: str, *, origin: str = "accepted",
          run: Runner = _run, home: Path | None = None,
          sleep: Callable[[float], None] = time.sleep,
          merge_lock_path: Path | None = None,
          merge_target_path: Path | None = None,
          state_root: Path | None = None,
          repo_name: str | None = None,
          work_item_ref: str | None = None) -> dict:
    """Rebase, check, review, fast-forward, push and reinstall. `{"ok": True, "sha": ...}` or a failure
    (`code`, `detail`; `sha` once `main` moved; `review`, the kept verdict; `check`, the check's PASS line;
    `safety_paths`, the safety-relevant files it changes, from a clean review on;
    `rollback_ref`, local ref created before fast-forwarding `main`;
    `branch_kept`, whether the local branch is still there). Nothing is forced; a failure leaves `main` as is
    unless the code says it was merged.

    When `merge_lock_path` is provided, Stage A (worktree, rebase, check.sh, review_gate) runs unlocked
    and Stage B (final reconciliation, disjoint-file fast-rebase + check.sh if `main` moved, merge, push,
    reinstall, sync) runs under `fcntl.flock(merge_lock_path)`.

    When `origin == "self-proposed"`, any change touching `SAFETY_PATHS` or benchmark grader paths is
    refused with `safety_path_requires_human` before checks or merge."""
    if origin not in ORIGINS:
        return _fail("usage", f"unknown origin {origin!r}; expected one of: {', '.join(ORIGINS)}")
    repo = Path(repo)
    home = home or Path.home()

    def git(*args: str, timeout: int = 60, cwd: Path = repo) -> subprocess.CompletedProcess:
        # Replace refs are ignored: the branch's tests could have made one in the shared repository.
        return run(["git", "--no-replace-objects", "-C", str(cwd), *args], timeout)

    def git_retry(*args: str, timeout: int = STEP_TIMEOUT, retries: int = NET_RETRIES) -> subprocess.CompletedProcess:
        attempts = max(1, retries)
        for attempt in range(attempts):
            proc = git(*args, timeout=timeout)
            if proc.returncode == 0 or attempt == attempts - 1 or not _is_transient_git_error(proc):
                return proc
            sleep(NET_BACKOFF_S[min(attempt, len(NET_BACKOFF_S) - 1)])
        return proc

    def _disjoint_moved_check(base_sha: str, cur_main: str, fetch_head: str,
                              changed_set: set[str]) -> tuple[bool, dict | None]:
        """Return (True, None) when `main` and `origin/main` fast-forwarded together on disjoint files."""
        if cur_main != fetch_head:
            return False, _fail("main_moved", "main or origin/main moved meanwhile; the branch needs a new check and review")
        if git("merge-base", "--is-ancestor", base_sha, cur_main).returncode != 0:
            return False, _fail("main_moved", "main history was rewritten; the branch needs a new check and review")
        intervening = git(
            "diff", "--name-only", "--no-renames", "--ignore-submodules=none", "-z", f"{base_sha}..{cur_main}"
        )
        if intervening.returncode != 0:
            return False, _fail("diff_failed", _tail(intervening))
        intervening_paths = [p for p in intervening.stdout.split("\0") if p]
        if not intervening_paths or not changed_set or not changed_set.isdisjoint(set(intervening_paths)):
            return False, _fail("main_moved", "main moved with overlapping files; the branch needs a new check and review")
        if any(p == "AGENTS.md" or p.startswith("core/skills/reviewing-changes/") for p in intervening_paths):
            return False, _fail("main_moved", "main moved review rules; the branch needs a new check and review")
        return True, None

    tmp = Path(tempfile.mkdtemp(prefix="loome-self-apply-"))
    wt = tmp / "wt"
    try:
        # Stage A snapshot (briefly locked when `merge_lock_path` is provided so `main`/worktree creation
        # never races another slot's Stage B; released before rebase, check.sh, and review_gate).
        with _optional_lock(merge_lock_path):
            problem = _checkout_problem(git)
            if problem:
                return problem
            fetched = git_retry("fetch", "--quiet", "origin", "main", timeout=STEP_TIMEOUT)
            if fetched.returncode != 0:
                return _fail("fetch_failed", _tail(fetched))
            base = git("rev-parse", "main").stdout.strip()
            origin_sha = git("rev-parse", "FETCH_HEAD").stdout.strip()
            if base != origin_sha:
                if git("merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD").returncode == 0:
                    ff_a = git("merge", "--ff-only", "FETCH_HEAD")
                    if ff_a.returncode != 0:
                        return _fail("main_not_synced", "main and origin/main differ; sync them first")
                    base = git("rev-parse", "main").stdout.strip()
                else:
                    return _fail("main_not_synced", "main and origin/main differ; sync them first")
            added = git("worktree", "add", "--detach", str(wt), f"refs/heads/{branch}")
            if added.returncode != 0:
                return _fail("worktree_failed", _tail(added))
        tip = git("rev-parse", "HEAD", cwd=wt).stdout.strip()
        rebased = git("rebase", base, cwd=wt, timeout=300)
        if rebased.returncode != 0:
            return _abort_rebase_and_fail(git, wt, base, rebased)
        # Fixed before the branch's own tests run: what is reviewed and merged is this commit.
        sha = git("rev-parse", "HEAD", cwd=wt).stdout.strip()
        # No rename detection and NUL-separated: a moved or oddly named file is still named.
        changed = git("diff", "--name-only", "--no-renames", "--ignore-submodules=none", "-z", f"{base}..{sha}", cwd=wt)
        if changed.returncode != 0:
            return _fail("diff_failed", _tail(changed))
        changed_paths = [p for p in changed.stdout.split("\0") if p]
        changed_set = set(changed_paths)
        safety = safety_relevant(changed_paths)
        if origin == "self-proposed":
            blocked = self_proposed_blocked_paths(changed_paths)
            if blocked:
                return _fail("safety_path_requires_human",
                             f"self-proposed upgrade touches safety or grader paths: {', '.join(blocked)}",
                             safety_paths=blocked, origin=origin)
        check_timeout = _resolve_check_timeout(repo, state_root=state_root, repo_name=repo_name)
        check_line, check_err = _execute_check(wt, base, check_timeout, run)
        if check_err is not None:
            return check_err
        assert check_line is not None

        # Before spending review tokens, verify `main` hasn't moved with overlapping files.
        with _optional_lock(merge_lock_path):
            fetched_mid = git_retry("fetch", "--quiet", "origin", "main", timeout=STEP_TIMEOUT)
            if fetched_mid.returncode != 0:
                return _fail("fetch_failed", _tail(fetched_mid))
            problem = _checkout_problem(git)
            if problem:
                return problem
            cur_main_mid = git("rev-parse", "main").stdout.strip()
            fetch_head_mid = git("rev-parse", "FETCH_HEAD").stdout.strip()
            if cur_main_mid != base or fetch_head_mid != base:
                if merge_lock_path is None:
                    return _fail("main_moved", "main or origin/main moved meanwhile; the branch needs a new check and review")
                ok_disjoint, err = _disjoint_moved_check(base, cur_main_mid, fetch_head_mid, changed_set)
                if not ok_disjoint:
                    assert err is not None
                    return err

        reviewed = review_gate(repo, base, sha)
        if reviewed.get("ok") is not True:
            return reviewed
        kept: dict = {"review": reviewed["review"], "check": check_line, "safety_paths": safety}

        # Stage B (serialized under `merge_lock_path` when provided): reconcile `main`, merge, push, reinstall, sync.
        with _optional_lock(merge_lock_path):
            problem = _checkout_problem(git)
            if problem:
                return {**problem, **kept}
            fetched_b = git_retry("fetch", "--quiet", "origin", "main", timeout=STEP_TIMEOUT)
            if fetched_b.returncode != 0:
                return _fail("fetch_failed", _tail(fetched_b), **kept)
            cur_main = git("rev-parse", "main").stdout.strip()
            fetch_head = git("rev-parse", "FETCH_HEAD").stdout.strip()
            if cur_main != fetch_head:
                if merge_lock_path is not None and git("merge-base", "--is-ancestor", cur_main, fetch_head).returncode == 0:
                    ff = git("merge", "--ff-only", fetch_head)
                    if ff.returncode != 0:
                        return _fail("main_moved", "main or origin/main moved meanwhile; the branch needs a new check and review", **kept)
                    cur_main = git("rev-parse", "main").stdout.strip()
                else:
                    return _fail("main_moved", "main or origin/main moved meanwhile; the branch needs a new check and review", **kept)

            target_sha = sha
            target_base = base
            if cur_main != base:
                if merge_lock_path is None:
                    return _fail("main_moved", "main or origin/main moved meanwhile; the branch needs a new check and review", **kept)
                ok_disjoint, err = _disjoint_moved_check(base, cur_main, fetch_head, changed_set)
                if not ok_disjoint:
                    assert err is not None
                    return {**err, **kept}
                rebased2 = git("rebase", "--onto", cur_main, base, cwd=wt, timeout=300)
                if rebased2.returncode != 0:
                    return _abort_rebase_and_fail(git, wt, cur_main, rebased2, **kept)
                new_sha = git("rev-parse", "HEAD", cwd=wt).stdout.strip()
                new_changed = git(
                    "diff", "--name-only", "--no-renames", "--ignore-submodules=none", "-z", f"{cur_main}..{new_sha}", cwd=wt
                )
                if new_changed.returncode != 0:
                    return _fail("diff_failed", _tail(new_changed), **kept)
                new_changed_set = {p for p in new_changed.stdout.split("\0") if p}
                if new_changed_set != changed_set:
                    return _fail(
                        "main_moved",
                        "rebased file scope changed after disjoint rebase; the branch needs a new check and review",
                        **kept,
                    )
                check2_line, check2_err = _execute_check(wt, cur_main, check_timeout, run, **kept)
                if check2_err is not None:
                    return check2_err
                assert check2_line is not None
                fetched_c = git_retry("fetch", "--quiet", "origin", "main", timeout=STEP_TIMEOUT)
                if fetched_c.returncode != 0:
                    return _fail("fetch_failed", _tail(fetched_c), **kept)
                if {git("rev-parse", ref).stdout.strip() for ref in ("main", "FETCH_HEAD")} != {cur_main}:
                    return _fail("main_moved", "main or origin/main moved meanwhile; the branch needs a new check and review", **kept)
                kept["check"] = check2_line
                kept["review_reused_after_disjoint_rebase"] = True
                kept["reviewed_base"] = base
                kept["reviewed_sha"] = sha
                kept["merged_base"] = cur_main
                target_sha = new_sha
                target_base = cur_main

            ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            rollback_ref = f"{ROLLBACK_PREFIX}{ts}-{target_base[:8]}"
            ref_proc = git("update-ref", rollback_ref, target_base)
            if ref_proc.returncode != 0:
                return _fail("rollback_ref_failed", _tail(ref_proc), **kept)
            kept["rollback_ref"] = rollback_ref
            kept["rollback_base"] = target_base
            if merge_target_path is not None:
                if merge_target_path.is_symlink():
                    return _fail("merge_target_failed", f"refusing symlinked merge target path: {merge_target_path}", **kept)
                merge_target_path.parent.mkdir(parents=True, exist_ok=True)
                mt_fd, mt_tmp_name = tempfile.mkstemp(prefix=".merge-target-", dir=str(merge_target_path.parent))
                mt_tmp = Path(mt_tmp_name)
                try:
                    os.fchmod(mt_fd, 0o600)
                    with os.fdopen(mt_fd, "w", encoding="utf-8") as mt_fh:
                        mt_fh.write(target_sha + "\n")
                    os.replace(mt_tmp, merge_target_path)
                except BaseException:
                    try:
                        mt_tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
            merged = git("merge", "--ff-only", target_sha)
            if merged.returncode != 0:
                return _fail("merge_failed", _tail(merged), **kept)
            if git("rev-parse", "main").stdout.strip() != target_sha:
                return _fail("merge_failed", "main did not move to the checked commit", **kept)

            effective_sr = state_root
            if effective_sr is None:
                env_sr = (os.environ.get("LOOME_STATE_ROOT") or "").strip()
                if env_sr:
                    effective_sr = Path(env_sr)
                else:
                    try:
                        import config as cfg_mod
                        effective_sr = cfg_mod.state_root()
                    except Exception:
                        effective_sr = None
            if effective_sr is not None:
                try:
                    import full_suite_batch
                    full_suite_batch.record_change(
                        effective_sr,
                        repo_name or ("loome" if is_loome_checkout(repo) else repo.name),
                        target_sha,
                        work_item_ref=work_item_ref,
                    )
                except (OSError, ValueError):
                    pass

            git("worktree", "remove", "--force", str(wt))
            shutil.rmtree(tmp, ignore_errors=True)
            # Merged as rebased commits, so the local ref is no longer needed, unless it gained commits meanwhile.
            # Git also keeps a branch that is checked out in a worktree.
            gone = git("rev-parse", f"refs/heads/{branch}").stdout.strip() == tip and git("branch", "-D", branch).returncode == 0
            kept["branch_kept"] = not gone
            pushed = git_retry("push", "origin", f"{target_sha}:refs/heads/main", timeout=STEP_TIMEOUT)  # only what was reviewed
            if pushed.returncode != 0:
                return _fail("push_failed", _tail(pushed), sha=target_sha, **kept)
            installed = home / ".loome" / "install" / "loome.py"
            done = install(repo, installed, run)
            if not done.pop("ok"):
                return _fail(done.pop("code"), done.pop("detail"), sha=target_sha, **done, **kept)
            kept.update(done)
            synced = run([sys.executable, str(installed), "sync"], STEP_TIMEOUT)
            if synced.returncode != 0:
                return _fail("sync_failed", _tail(synced), sha=target_sha, **kept)
            return {"ok": True, "sha": target_sha, **kept}
    finally:
        if wt.exists():
            git("worktree", "remove", "--force", str(wt))
        shutil.rmtree(tmp, ignore_errors=True)


def rollback(repo: str | Path, ref: str, *, run: Runner = _run, home: Path | None = None,
             push: bool = False) -> dict:
    """Deterministically roll back `main` to a `refs/loome/rollback/...` ref.

    Restores `main` directly via `git reset --hard` only when `main` has not been pushed to `origin/main`.
    When `main` has already been pushed, creates a clean `git revert` commit instead of rewriting history.
    """
    repo = Path(repo)
    home = home or Path.home()
    if not isinstance(ref, str) or not ref.strip() or ref.startswith("-") or ".." in ref:
        return _fail("usage", f"invalid rollback ref {ref!r}")
    full_ref = ref if ref.startswith(ROLLBACK_PREFIX) else f"{ROLLBACK_PREFIX}{ref}"
    if not _ROLLBACK_REF_RE.fullmatch(full_ref):
        return _fail("usage", f"invalid rollback ref {ref!r}")

    def git(*args: str, timeout: int = 60, cwd: Path = repo) -> subprocess.CompletedProcess:
        return run(["git", "--no-replace-objects", "-C", str(cwd), *args], timeout)

    problem = _checkout_problem(git)
    if problem:
        return problem
    if git("show-ref", "--verify", "--quiet", full_ref).returncode != 0:
        return _fail("rollback_ref_not_found", f"unknown rollback ref {full_ref!r}")
    verified = git("rev-parse", "--verify", f"{full_ref}^{{commit}}")
    if verified.returncode != 0:
        return _fail("rollback_ref_not_found", f"unknown rollback ref {full_ref!r}")
    target_sha = verified.stdout.strip()
    head_sha = git("rev-parse", "main").stdout.strip()
    if head_sha == target_sha:
        return {"ok": True, "action": "noop", "sha": target_sha, "rollback_ref": full_ref}
    if git("merge-base", "--is-ancestor", target_sha, head_sha).returncode != 0:
        return _fail("rollback_not_ancestor",
                     f"rollback target {target_sha[:8]} is not an ancestor of main ({head_sha[:8]})",
                     rollback_ref=full_ref, target_sha=target_sha)

    origin_proc = git("rev-parse", "--verify", "origin/main")
    can_reset = (
        origin_proc.returncode != 0
        or git("merge-base", "--is-ancestor", origin_proc.stdout.strip(), target_sha).returncode == 0
    )

    installed = home / ".loome" / "install" / "loome.py"

    def maybe_reinstall() -> dict:
        if not installed.is_file():
            return {"ok": True}
        return install(repo, installed, run)

    if can_reset:
        reset_proc = git("reset", "--hard", target_sha)
        if reset_proc.returncode != 0:
            return _fail("rollback_failed", _tail(reset_proc), rollback_ref=full_ref, target_sha=target_sha)
        done = maybe_reinstall()
        if not done.pop("ok"):
            return _fail(done.pop("code"), done.pop("detail"), sha=target_sha,
                         rollback_ref=full_ref, action="reset", **done)
        return {"ok": True, "action": "reset", "sha": target_sha, "rollback_ref": full_ref, **done}

    rev_proc = git("revert", "--no-edit", f"{target_sha}..{head_sha}")
    if rev_proc.returncode != 0:
        git("revert", "--abort")
        return _fail("rollback_revert_failed", _tail(rev_proc), rollback_ref=full_ref, target_sha=target_sha)
    new_sha = git("rev-parse", "main").stdout.strip()
    if push:
        pushed = git("push", "origin", f"{new_sha}:refs/heads/main", timeout=STEP_TIMEOUT)
        if pushed.returncode != 0:
            return _fail("push_failed", _tail(pushed), sha=new_sha, rollback_ref=full_ref,
                         target_sha=target_sha, action="revert")
    done = maybe_reinstall()
    if not done.pop("ok"):
        return _fail(done.pop("code"), done.pop("detail"), sha=new_sha, rollback_ref=full_ref,
                     target_sha=target_sha, action="revert", pushed=bool(push), **done)
    return {"ok": True, "action": "revert", "sha": new_sha, "target_sha": target_sha,
            "rollback_ref": full_ref, "pushed": bool(push), **done}


def auto_accept_policy(repo: str | Path, *, name: str | None = None, conf=None) -> dict:
    """Resolve the per-repo `auto_accept` policy for `repo` (default: disabled)."""
    import config as cfg_mod
    return cfg_mod.resolve_repo_auto_accept(repo, conf=conf, name=name)


def for_tick(repo: str, branch: str, *, origin: str = "accepted",
             name: str | None = None, conf=None) -> dict | None:
    """The tick's hook: None unless `repo` has `auto_accept` enabled in its repository config
    and is a loome checkout (for the loome self-reinstall path). Non-loome repos configured with
    `delivery.repositories.<repo>.auto_accept` proceed through `acceptance.for_tick` (which
    honors explicit `auto_accept: true/false` and falls back to `review_gate` when unset) and
    autopilot's auto-accept recovery loop."""
    policy = auto_accept_policy(repo, name=name, conf=conf)
    if not policy.get("enabled") or not is_loome_checkout(repo):
        return None
    return apply(repo, branch) if origin == "accepted" else apply(repo, branch, origin=origin)


def for_command(repo: Path | None, branch: str, *, origin: str = "accepted") -> dict:
    """`delivery.py self-apply <branch>`. `repo` is the checkout the install was made from, never an
    argument: the command runs without asking, so nothing on its command line may name another repository."""
    if origin not in ORIGINS:
        raise SelfApplyError("usage", f"unknown origin {origin!r}; expected one of: {', '.join(ORIGINS)}")
    if repo is None or not is_loome_checkout(repo):
        raise SelfApplyError("no_checkout", "this install records no loome source checkout on this machine")
    known = _run(["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], 60)
    if branch == "main" or known.returncode != 0:
        raise SelfApplyError("usage", f"{branch!r} is not a local branch of {repo} to merge into main")
    os.chdir(Path.home())  # `doctor` and the state root choose their install from the directory
    sr: Path | None = None
    try:
        import config as cfg_mod
        cand = cfg_mod.state_root()
        if cand is not None and not cand.is_symlink():
            cand.mkdir(parents=True, exist_ok=True)
            if cand.is_dir() and os.access(cand, os.W_OK):
                sr = cand
    except Exception:
        sr = None
    lock_path = (sr / "autopilot" / "self-apply.lock") if sr is not None else None
    try:
        out = apply(repo, branch, origin=origin, merge_lock_path=lock_path, state_root=sr, repo_name="loome")
    except Exception as exc:  # noqa: BLE001 - the caller gets a code, as in the tick
        raise SelfApplyError("apply_error", f"{type(exc).__name__}: {exc}") from exc
    if not out["ok"]:
        raise SelfApplyError(out["code"], out["detail"],
                             **{k: v for k, v in out.items() if k not in ("ok", "code", "detail")})
    return {k: v for k, v in out.items() if k != "ok"}
